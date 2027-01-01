"""The stack file (#337): the generator and its two outputs, the layout that
ADR-0006's amendment freezes, the init service's password, and what Ops says
about the file's revision. The Podman unit bundle (#344) lives at the end: its
generator, its units, and their parity with the full stack file.

The layout tests read `docker compose config --format json`, which is Compose's
own reading of each file with no .env, and skip where Compose isn't installed
(CI has it)."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from patchbay import __version__, cli, db as pdb, debug_proxy, stack
from patchbay.config import load_settings

ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = ROOT / "stack" / "compose.template.yaml"
FULL, APP = ROOT / "compose.yaml", ROOT / "compose.app.yaml"

_spec = importlib.util.spec_from_file_location("stack_file", ROOT / "scripts" / "stack_file.py")
gen = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gen)
sys.path.insert(0, str(ROOT / "scripts"))
import check_bundle_parity as parity    # noqa: E402  (the #345 check; imports stack_file)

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

def _compose_json(path: Path, tmp_path: Path, profile: str | None = None,
                  override: Path | None = None) -> dict:
    if not shutil.which("docker"):
        pytest.skip("docker isn't installed")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    shutil.copy(path, scratch / "compose.yaml")
    if override:
        shutil.copy(override, scratch / "compose.override.yaml")
    env = {k: v for k, v in os.environ.items()
           if k in ("PATH", "HOME", "DOCKER_CONFIG", "DOCKER_HOST", "XDG_RUNTIME_DIR")}
    try:
        out = subprocess.run(["docker", "compose", *(["--profile", profile] if profile else []),
                               "config", "--format", "json"], cwd=scratch,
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


@pytest.fixture(scope="module")
def debug(tmp_path_factory):
    return _compose_json(FULL, tmp_path_factory.mktemp("debug"), profile="debug")


def test_the_synology_override_restarts_every_service(full, tmp_path):
    """It names each service that the stack file restarts, and no other (#830)."""
    merged = _compose_json(FULL, tmp_path,
                           override=ROOT / "stack" / "compose.override.synology.yaml")
    assert set(merged["services"]) == set(full["services"])
    for name, service in full["services"].items():
        want = "always" if service["restart"] == "unless-stopped" else service["restart"]
        assert merged["services"][name] == {**service, "restart": want}, name


def test_the_snap_override_removes_no_new_privileges(tmp_path):
    """It names each service that sets it, and changes nothing else (#832)."""
    for d in ("plain", "merged"):
        (tmp_path / d).mkdir()
    plain = _compose_json(FULL, tmp_path / "plain", profile="debug")["services"]
    merged = _compose_json(FULL, tmp_path / "merged", profile="debug",
                           override=ROOT / "stack" / "compose.override.snap.yaml")["services"]
    override = (ROOT / "stack" / "compose.override.snap.yaml").read_text()
    assert set(re.findall(r"^  ([\w-]+):$", override, re.M)) == {
        name for name, s in plain.items() if "security_opt" in s}
    assert merged == {name: {k: v for k, v in s.items() if k != "security_opt"}
                      for name, s in plain.items()}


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


def test_debug_proxy_is_off_unless_the_profile_names_it(full, app, debug):
    """#339: a plain `up -d` starts neither it nor anything it needs, and the
    app file has no engines to open."""
    assert "debug-proxy" not in full["services"]
    assert "debug-proxy" not in app["services"]
    assert set(debug["services"]) == set(full["services"]) | {"debug-proxy"}
    assert "debug-proxy" not in APP.read_text(encoding="utf-8")


def test_debug_proxy_publishes_the_monitoring_ui_on_loopback_only(debug):
    """Only the monitoring engine: the config backup engine has no web
    listener, since patchbay reads its repository (#357)."""
    s = debug["services"]["debug-proxy"]
    assert sorted((p["target"], str(p["published"]), p["host_ip"], p.get("protocol", "tcp"))
                  for p in s["ports"]) == [(8000, "8000", "127.0.0.1", "tcp")]
    # no engine publishes anything itself
    assert sorted(n for n, x in debug["services"].items() if x.get("ports")) == \
        ["debug-proxy", "patchbay"]


def test_debug_proxy_is_confined_and_keeps_nothing(debug):
    s = debug["services"]["debug-proxy"]
    assert s["image"] == debug["services"]["patchbay"]["image"]
    assert s["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in s["security_opt"]
    assert s["environment"]["PATCHBAY_STACK"] == str(stack.REVISION)
    assert s["entrypoint"] == ["patchbay", "stack", "proxy"]
    assert s["restart"] == "no"
    # no volume, no dependency (so opening or closing it restarts nothing),
    # no secret: its /data is a tmpfs, so down -v leaves nothing behind
    assert not s.get("volumes") and not s.get("depends_on")
    assert s["tmpfs"] == ["/data"]
    assert set(s["environment"]) == {"TZ", "PATCHBAY_STACK"}
    assert "networks" not in s or set(s["networks"]) == {"default"}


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
    assert set(full["volumes"]) == {"data", "share", "requests", "requests-config-backup", "link",
                                    "link-config-backup", "configs", "engine-secrets", "dbdata",
                                    "lnms_data"}
    m = {name: _mounts(s) for name, s in full["services"].items()}
    for name in ("patchbay", "poller"):
        assert m[name]["/data"] == ("data", False)
        assert m[name]["/share"] == ("share", False)
        assert m[name]["/run/patchbay/requests"] == ("requests", False)    # #353: patchbay writes
        assert m[name]["/run/patchbay/requests-config-backup"] == ("requests-config-backup", False)
        assert m[name]["/run/patchbay/link"] == ("link", True)             # the engine writes
        assert m[name]["/run/patchbay/configs"] == ("configs", False)
        assert m[name]["/run/patchbay/link-config-backup"] == ("link-config-backup", True)
    # #408: the engine that connects to devices never mounts the token's volume
    assert "/run/patchbay/link" not in m["config-backup"]
    assert m["config-backup"]["/run/patchbay/link-config-backup"] == ("link-config-backup", False)
    assert not any("/run/patchbay/link-config-backup" in m[n] for n in m if n not in
                   ("patchbay", "poller", "config-backup"))
    cb = full["services"]["config-backup"]
    assert cb["security_opt"] == ["no-new-privileges:true"] and cb["cap_drop"] == ["ALL"]
    assert sorted(cb["cap_add"]) == ["CHOWN", "DAC_OVERRIDE", "SETGID", "SETUID"]
    assert m["monitor"]["/run/patchbay/requests"] == ("requests", False)  # #415: removes an SNMP request
    # #425: the config backup engine reads its own requests, to forget a host
    # key, and never the requests volume, which can hold an SNMP secret
    assert "/run/patchbay/requests" not in m["config-backup"]
    assert m["config-backup"]["/run/patchbay/requests-config-backup"] == (
        "requests-config-backup", True)
    assert not any("/run/patchbay/requests-config-backup" in m[n] for n in m if n not in
                   ("patchbay", "poller", "config-backup"))
    assert "/run/patchbay/requests" not in m["monitor-poller"]
    assert m["monitor"]["/run/patchbay/link"] == ("link", False)
    assert m["monitor-poller"]["/run/patchbay/link"] == ("link", True)    # #400: it only looks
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
                       ("/run/patchbay/requests-config-backup", 700),
                       ("/run/patchbay/engine", 700), ("/share", 755)):   # a sync client reads it
        assert re.search(rf"mkdir -m {mode} [^\n]*{re.escape(path)}( |$)", text, re.M), path
        assert re.search(rf"chown patchbay:patchbay [^\n]*{re.escape(path)}( |$)", text, re.M), path
    assert "mkdir -m 755 /run/patchbay " in text
    assert "/run/patchbay/configs" not in text    # the config backup engine writes it
    # the link mount points are root's, group 10001, mode 0750, as the engines' setup
    # leaves them, so a first mount by this image gives a new volume that owner (#438)
    assert re.search(r"mkdir -m 750 /run/patchbay/link /run/patchbay/link-config-backup", text)
    assert re.search(r"chown 0:10001 /run/patchbay/link /run/patchbay/link-config-backup", text)


DOCKERFILES = {"patchbay": "Dockerfile", "patchbay-monitor": "images/monitor/Dockerfile",
               "patchbay-config-backup": "images/config-backup/Dockerfile"}
# (volume, image) pairs whose image has no mount point with the volume's owner, and why
# nothing goes wrong. Podman gives an empty volume to root, or to the container's user,
# when such an image mounts it (#438, #671).
NO_MOUNT_POINT = {
    ("engine-secrets", "mariadb"): "an upstream image; init has written the password into the "
                                   "volume before it starts, and Podman leaves a volume with files alone",
    ("configs", "patchbay"): "the config backup engine owns it, and its start sets the owner "
                             "and mode each time (images/config-backup/entrypoint.sh)",
    ("configs", "patchbay-config-backup"): "upstream's own folder, which its Dockerfile doesn't make",
}


def _mount_points(dockerfile: str) -> dict[str, tuple[str, str]]:
    """The folders that a Dockerfile makes: path -> (owner, mode)."""
    modes, owners = {}, {}
    for line in dockerfile.replace("\\\n", " ").splitlines():
        if not line.startswith("RUN "):
            continue
        for cmd in line[4:].split("&&"):
            word = cmd.split()
            if word[:2] == ["mkdir", "-m"]:
                modes.update(dict.fromkeys(word[3:], word[2]))
            elif word[:1] == ["chown"]:
                owner = word[1].replace("patchbay:patchbay", "10001:10001")
                owners.update(dict.fromkeys(word[2:], owner))
    return {path: (owners.get(path, "0:0"), mode) for path, mode in modes.items()}


def _shared_volumes(template: str) -> dict[str, dict[str, str]]:
    """The named volumes that more than one image mounts: volume -> image -> path."""
    mounts: dict[str, dict[str, str]] = {}
    for svc in gen.load_yaml(gen.render("full", template))["services"].values():
        image = re.sub(r":.*", "", svc["image"].rpartition("/")[2])
        for entry in svc.get("volumes") or []:
            source, path = re.sub(r"\$\{\w+:-([\w-]+)\}", r"\1", entry).split(":")[:2]
            mounts.setdefault(source, {})[image] = path
    return {v: by for v, by in mounts.items() if len(by) > 1}


def _mount_point_problems(template: str, dockerfiles: dict[str, str]) -> list[str]:
    points = {image: _mount_points(text) for image, text in dockerfiles.items()}
    out = []
    for volume, images in _shared_volumes(template).items():
        found = {image: points.get(image, {}).get(path) for image, path in images.items()
                 if (volume, image) not in NO_MOUNT_POINT}
        out += [f"{image} has no {images[image]} for the volume {volume}"
                for image, point in found.items() if point is None]
        if len(set(found.values()) - {None}) > 1:
            out.append(f"the images disagree on the volume {volume}: {found}")
    return out


def test_every_image_that_shares_a_volume_has_its_mount_point():
    """Any container can be the first to mount a new volume, and Podman 5 sets an empty
    one's owner again at each start, so each image needs the folder, with one owner and
    mode in all of them (#438, #671)."""
    template = TEMPLATE.read_text()
    files = {image: (ROOT / path).read_text() for image, path in DOCKERFILES.items()}
    shared = _shared_volumes(template)
    assert set(shared) == {"requests", "requests-config-backup", "link", "link-config-backup",
                           "configs", "engine-secrets"}
    assert _mount_point_problems(template, files) == []
    # each exception is a pair that exists and still has no folder
    for volume, image in NO_MOUNT_POINT:
        assert _mount_points(files.get(image, "")).get(shared[volume][image]) is None, (volume, image)
    # what patchbay writes and its engines read is patchbay's
    assert _mount_points(files["patchbay-monitor"])["/run/patchbay/requests"] == ("10001:10001", "700")


@pytest.mark.parametrize("old,new,want", [
    ("mkdir -m 700 /run/patchbay/requests /run/patchbay/engine", "mkdir -m 700 /run/patchbay/engine",
     "patchbay-monitor has no /run/patchbay/requests for the volume requests"),
    ("chown 10001:10001 /run/patchbay/requests /run/patchbay/engine", "chown 10001:10001 /run/patchbay/engine",
     "the images disagree on the volume requests"),
    ("mkdir -m 700 /run/patchbay/requests", "mkdir -m 755 /run/patchbay/requests",
     "the images disagree on the volume requests"),
])
def test_a_missing_or_different_mount_point_is_named(old, new, want):
    files = {image: (ROOT / path).read_text() for image, path in DOCKERFILES.items()}
    assert old in files["patchbay-monitor"]
    files["patchbay-monitor"] = files["patchbay-monitor"].replace(old, new)
    assert any(p.startswith(want) for p in _mount_point_problems(TEMPLATE.read_text(), files))


def test_the_release_attaches_the_files_and_the_unit_bundle():
    text = (ROOT / ".github" / "workflows" / "release.yml").read_text()
    assert ('gh release upload "$TAG" compose.yaml compose.app.yaml patchbay-quadlet.tar.gz'
            in text)
    assert "scripts/stack_file.py --check" in text
    assert "scripts/stack_file.py --bundle patchbay-quadlet.tar.gz" in text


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


def test_ops_shows_the_podman_steps_under_podman(settings, clean_env, monkeypatch):
    clean_env.setenv("PATCHBAY_STACK", "1")
    clean_env.setenv("container", "podman")
    monkeypatch.setattr(stack, "REVISION", 2)
    page = _ops()
    assert "Your Podman unit bundle is behind." in page and "refresh the units" in page
    assert "stack file" not in page.split('id="stack-file"')[1].split("</pre>")[0]
    assert (f"curl -fsSLO https://github.com/dsmorgan/patchbay/releases/download/v{__version__}"
            "/patchbay-quadlet.tar.gz") in page
    for step in ("rm -f ~/.config/containers/systemd/patchbay*.container ~/.config/containers/systemd/patchbay*.volume ~/.config/containers/systemd/patchbay*.network",
                 "tar -xz -C ~/.config/containers/systemd -f patchbay-quadlet.tar.gz",
                 "systemctl --user daemon-reload", "systemctl --user start patchbay"):
        assert step in page
    assert "docker compose" not in page


def test_ops_shows_the_docker_steps_when_the_container_is_not_podman(settings, clean_env, monkeypatch):
    clean_env.setenv("PATCHBAY_STACK", "1")
    clean_env.setenv("container", "oci")
    monkeypatch.setattr(stack, "REVISION", 2)
    page = _ops()
    assert "docker compose up -d" in page and "patchbay-quadlet" not in page


def test_the_podman_steps_remove_the_old_units_before_extracting():
    block = stack.refresh_podman()
    steps = block.split(" && \\\n")
    assert block.count("\n") == len(steps) - 1     # one chain: a failed step stops the rest
    assert [s.split()[0] for s in steps] == ["rm", "curl", "tar", "systemctl", "rm", "tar",
                                             "systemctl", "systemctl"]
    # a unit that a release drops stops only while its file is still there (#515)
    assert steps[3] == "systemctl --user stop patchbay" and steps[-1] == "systemctl --user start patchbay"
    assert stack.under_podman({"container": "podman"}) and not stack.under_podman({})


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


# --- the Podman unit bundle (#344) -------------------------------------------------------

QUADLET = ROOT / "quadlet"
UNITS = gen.render_bundle(TEMPLATE.read_text())


def _pinned(service: str) -> str:
    """The database's or cache's image as the template pins it: tag and
    digest (#515). Read here, so that a new digest needs no test change."""
    found = re.search(rf"^  {service}:\n    image: (\S+:\S+@sha256:[0-9a-f]{{64}})$",
                      TEMPLATE.read_text(), re.M)
    assert found, f"{service} isn't pinned by tag and digest"
    return found[1]
TAG = __version__                       # the bundle names the release, never `latest`


def _ini(text: str) -> dict[str, dict[str, list[str]]]:
    """A unit file: group -> key -> values, in order."""
    out: dict[str, dict[str, list[str]]] = {}
    group = None
    for line in text.splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        if line.startswith("["):
            group = out.setdefault(line.strip("[]"), {})
        else:
            key, _, value = line.partition("=")
            group.setdefault(key, []).append(value)
    return out


def _unit(stem: str) -> dict[str, dict[str, list[str]]]:
    return _ini(UNITS[stem])


def test_the_committed_bundle_is_what_the_template_makes():
    on_disk = {p.name: p.read_text() for p in QUADLET.iterdir()}
    assert on_disk == UNITS, "run: PYTHONPATH=src python scripts/stack_file.py"


def test_check_fails_on_a_stale_or_extra_unit(monkeypatch, tmp_path, capsys):
    shutil.copytree(QUADLET, tmp_path / "quadlet")
    monkeypatch.setattr(gen, "QUADLET_DIR", tmp_path / "quadlet")
    assert gen.main(["--check"]) == 0
    (tmp_path / "quadlet" / "patchbay.container").write_text("[Container]\nImage=x\n")
    (tmp_path / "quadlet" / "patchbay-old.container").write_text("")
    assert gen.main(["--check"]) == 1
    err = capsys.readouterr().err
    assert "quadlet/patchbay.container" in err and "patchbay-old.container" in err
    assert (tmp_path / "quadlet" / "patchbay-old.container").exists()    # --check changes nothing
    assert gen.main([]) == 0                                             # rewrites the scratch copy
    assert not (tmp_path / "quadlet" / "patchbay-old.container").exists()
    assert gen.main(["--check"]) == 0


def test_the_unit_list_is_the_frozen_set():
    assert sorted(UNITS) == sorted([
        "patchbay.container", "patchbay-poller.container", "patchbay-init.container",
        "patchbay-monitor.container", "patchbay-monitor-poller.container",
        "patchbay-monitor-db.container", "patchbay-monitor-cache.container",
        "patchbay-config-backup.container",
        "patchbay-data.volume", "patchbay-share.volume", "patchbay-requests.volume",
        "patchbay-requests-config-backup.volume",
        "patchbay-link.volume", "patchbay-link-config-backup.volume", "patchbay-configs.volume", "patchbay-engine-secrets.volume",
        "patchbay-dbdata.volume", "patchbay-lnms_data.volume",
        "patchbay-default.network", "patchbay-engines.network"])
    assert not [n for n in UNITS if n.endswith(".pod")]


def test_the_archive_holds_the_units_at_its_top_level_and_is_reproducible(tmp_path):
    import tarfile
    out = tmp_path / "bundle.tar.gz"
    assert gen.main(["--bundle", str(out)]) == 0
    assert out.read_bytes() == gen.bundle_archive(UNITS)
    assert gen.bundle_archive(UNITS) == gen.bundle_archive(dict(reversed(UNITS.items())))
    with tarfile.open(out) as tar:
        names = tar.getnames()
        assert sorted(names) == sorted(UNITS)           # no directory: tar -xz -C works as is
        assert all(m.isfile() and m.mode == 0o644 and m.mtime == 0 for m in tar.getmembers())
        assert tar.extractfile("patchbay.container").read().decode() == UNITS["patchbay.container"]


@pytest.mark.parametrize("name, text", sorted(UNITS.items()))
def test_a_unit_uses_only_keys_that_podman_4_9_has(name, text):
    allowed = {"container": gen.CONTAINER_KEYS, "volume": gen.VOLUME_KEYS,
               "network": gen.NETWORK_KEYS}[name.rsplit(".", 1)[1]]
    for group, keys in _ini(text).items():
        assert group in {"Unit", "Container", "Service", "Install", "Volume", "Network"}
        assert set(keys) <= {"Unit": gen.UNIT_KEYS, "Service": gen.SERVICE_KEYS,
                             "Install": gen.INSTALL_KEYS}.get(group, allowed), (name, group)
    assert "AutoUpdate" not in text


def test_the_key_lists_have_none_of_the_keys_that_came_after_4_9():
    # Entrypoint=, GroupAdd=, NetworkAlias=, and StopTimeout= arrived in 5.x, and
    # Notify=healthy in 5.3: the units get the same effect through PodmanArgs=
    # and Network=NAME:alias=
    for keys in (gen.CONTAINER_KEYS, gen.UNIT_KEYS, gen.SERVICE_KEYS):
        assert not keys & {"Entrypoint", "GroupAdd", "NetworkAlias", "StopTimeout", "Pull"}
    assert "Notify=" not in "".join(UNITS.values())
    assert gen.MIN_PODMAN == "4.9"


def test_every_image_names_the_release_except_the_database_and_cache():
    for name in ("patchbay", "patchbay-poller", "patchbay-init"):
        assert _unit(f"{name}.container")["Container"]["Image"] == [f"{PATCHBAY_IMAGE}:{TAG}"]
    for name in ("patchbay-monitor", "patchbay-monitor-poller"):
        assert _unit(f"{name}.container")["Container"]["Image"] == [f"{PATCHBAY_IMAGE}-monitor:{TAG}"]
    assert _unit("patchbay-config-backup.container")["Container"]["Image"] == \
        [f"{PATCHBAY_IMAGE}-config-backup:{TAG}"]
    assert _unit("patchbay-monitor-db.container")["Container"]["Image"] == [f"docker.io/library/{_pinned('monitor-db')}"]
    assert _unit("patchbay-monitor-cache.container")["Container"]["Image"] == [f"docker.io/library/{_pinned('monitor-cache')}"]


def test_both_monitoring_services_carry_the_engines_health_check():
    """Podman ignores the image's own HEALTHCHECK (#515)."""
    services = gen.load_yaml(FULL.read_text())["services"]
    for name in ("monitor", "monitor-poller"):
        assert services[name]["healthcheck"]["test"] == ["CMD", "/usr/local/bin/healthcheck"]
        unit = _unit(f"patchbay-{name}.container")["Container"]
        assert unit["HealthCmd"] == ["/usr/local/bin/healthcheck"]


def test_one_unit_starts_stops_and_restarts_the_stack():
    root = _unit("patchbay.container")
    others = sorted(n[:-len(".container")] for n in UNITS
                    if n.endswith(".container") and n != "patchbay.container")
    assert sorted(w[:-len(".service")] for w in root["Unit"]["Wants"]) == others
    assert root["Install"] == {"WantedBy": ["default.target"]}
    for name in others:
        u = _unit(f"{name}.container")
        assert u["Unit"]["PartOf"] == ["patchbay.service"], name
        assert "Install" not in u, name
        assert u["Service"]["TimeoutStartSec"] == ["15min"], name        # the first pull


def test_init_is_a_oneshot_that_the_database_requires_and_follows():
    init = _unit("patchbay-init.container")
    assert init["Service"]["Type"] == ["oneshot"]
    assert init["Service"]["RemainAfterExit"] == ["yes"]
    assert "Restart" not in init["Service"]
    assert init["Container"]["PodmanArgs"] == ["--entrypoint=patchbay"]
    assert init["Container"]["Exec"] == ["stack init"]
    assert init["Container"]["Network"] == ["none"]
    assert init["Container"]["Tmpfs"] == ["/data"]
    assert init["Container"]["HealthCmd"] == ["none"]
    db = _unit("patchbay-monitor-db.container")["Unit"]
    assert db["Requires"] == ["patchbay-init.service"] and db["After"] == ["patchbay-init.service"]
    for name, u in UNITS.items():
        if name.endswith(".container") and name != "patchbay-monitor-db.container":
            assert "patchbay-init.service" not in _ini(u).get("Unit", {}).get("Requires", []), name


def test_after_orders_starts_and_only_a_oneshot_is_required():
    # a Requires= on a service that restarts would stop its dependents for good
    for name, text in UNITS.items():
        if name.endswith(".container"):
            for dep in _ini(text)["Unit"].get("Requires", []):
                assert dep == "patchbay-init.service", name
    mon = _unit("patchbay-monitor-poller.container")["Unit"]
    assert set(mon["After"]) == {"patchbay-monitor.service", "patchbay-monitor-db.service",
                                 "patchbay-monitor-cache.service"}
    assert set(mon["Wants"]) == set(mon["After"])


def test_every_unit_reads_the_env_file_and_none_sets_tz():
    for name, text in UNITS.items():
        if name.endswith(".container"):
            c = _ini(text)["Container"]
            want = ["%E/patchbay/init.env"] if name == "patchbay-init.container" else ["%E/patchbay/.env"]
            assert c["EnvironmentFile"] == want, name
            assert not [e for e in c.get("Environment", []) if e.startswith(("TZ=", "MYSQL_PASSWORD"))]


def test_the_poller_gets_its_minute_to_finish_a_poll():
    u = _unit("patchbay-poller.container")
    assert "--stop-timeout=60" in u["Container"]["PodmanArgs"]
    assert u["Service"]["TimeoutStopSec"] == ["90"]


def test_the_monitoring_engine_can_ping_under_both_runtimes():
    # LibreNMS pings a device before it adds one, and its pollers ping each
    # device; Docker's default capabilities have NET_RAW and Podman's don't (#520)
    services = gen.load_yaml(FULL.read_text())["services"]
    for service, unit in (("monitor", "patchbay-monitor.container"),
                          ("monitor-poller", "patchbay-monitor-poller.container")):
        assert "NET_RAW" in services[service]["cap_add"], service
        assert "NET_RAW" in _unit(unit)["Container"]["AddCapability"], unit
    for name, text in UNITS.items():
        if name.endswith(".container") and name not in (
                "patchbay-monitor.container", "patchbay-monitor-poller.container"):
            assert "NET_RAW" not in _ini(text)["Container"].get("AddCapability", []), name


def test_services_that_compose_restarts_restart_and_init_does_not():
    for name, text in UNITS.items():
        if name.endswith(".container") and name != "patchbay-init.container":
            assert _ini(text)["Service"]["Restart"] == ["always"], name


def test_the_loader_reads_what_the_template_uses_and_refuses_the_rest():
    doc = gen.load_yaml(
        'x: &a\n  k: "v # not a comment"   # a comment\n  l: [a, "b c",\n      d]\n'
        's:\n  one:\n    <<: *a\n    k: own\n    ports:\n      - target: 1\n        p: "2"\n'
        '      - ${A:-b}:/c:ro\n    e: *a\n  two:\nn: true\n')
    assert doc["s"]["one"]["k"] == "own" and doc["s"]["one"]["l"] == ["a", "b c", "d"]
    assert doc["s"]["one"]["ports"] == [{"target": "1", "p": "2"}, "${A:-b}:/c:ro"]
    assert doc["s"]["one"]["e"]["k"] == "v # not a comment"
    assert doc["s"]["two"] is None and doc["n"] is True
    for bad in ("a: |\n  x\n", "a: 'x'\n", "a: {b: c}\n", "a: *nope\n", "a: [b\n",
                "a:\n\t- b\n", "- a\nb: 1\n"):
        with pytest.raises(gen.YamlError):
            gen.load_yaml(bad)


def test_a_service_key_the_bundle_cant_express_fails_the_generator():
    bad = TEMPLATE.read_text().replace("  monitor-cache:\n", "  monitor-cache:\n    privileged: true\n", 1)
    with pytest.raises(ValueError, match="privileged"):
        gen.render_bundle(bad)


def test_a_service_in_a_profile_is_not_in_the_bundle():
    template = TEMPLATE.read_text().replace(
        "  monitor-cache:\n", "  monitor-cache:\n    profiles: [debug]\n", 1)
    assert "patchbay-monitor-cache.container" not in gen.render_bundle(template)


def test_the_bundle_matches_what_compose_reads(full):
    """Parity with `docker compose config` (#345): scripts/check_bundle_parity.py
    compares every service, field by field, with the differences listed in
    ALLOWED. CI runs the same script as its own step."""
    failures, applied = parity.check(full, QUADLET)
    assert failures == []
    assert applied                                  # the .env and tag differences are listed, not hidden


def _parity(full, tmp_path, mutate_compose=None, mutate_units=None, allowed=None):
    compose = json.loads(json.dumps(full))
    if mutate_compose:
        mutate_compose(compose)
    quadlet = tmp_path / "quadlet"
    shutil.copytree(QUADLET, quadlet, dirs_exist_ok=True)
    if mutate_units:
        mutate_units(quadlet)
    return parity.check(compose, quadlet, allowed)[0]


def _edit(name, old, new):
    def go(quadlet):
        path = quadlet / name
        assert old in path.read_text(), (name, old)
        path.write_text(path.read_text().replace(old, new, 1))
    return go


@pytest.mark.parametrize("what, compose, unit, want", [
    ("an image", lambda c: c["services"]["monitor-cache"].update(image="redis:8-alpine"), None,
     f"monitor-cache: image: compose redis:8-alpine, unit {_pinned('monitor-cache')}"),
    ("a read-only flag", lambda c: c["services"]["monitor-poller"]["volumes"][2].pop("read_only"), None,
     "monitor-poller: volume[/run/patchbay/link]: compose ('volume', 'link', False, ()), unit ('volume', 'link', True, ())"),
    ("a mount target", None, _edit("patchbay-monitor-db.container", ":/var/lib/mysql", ":/var/lib/mariadb"),
     "monitor-db: volume[/var/lib/mysql]"),
    ("an environment value", lambda c: c["services"]["config-backup"]["environment"].update(NEW="1"), None,
     "config-backup: env[NEW]: compose 1, unit (none)"),
    ("a unit's environment", None, _edit("patchbay-monitor-db.container", "MARIADB_USER=librenms", "MARIADB_USER=root"),
     "monitor-db: env[MARIADB_USER]: compose librenms, unit root"),
    ("the published port", None, _edit("patchbay.container", ":8113:", ":8114:"),
     "patchbay: port[8080/tcp]"),
    ("the bind address", None, _edit("patchbay.container", "0.0.0.0:8113", "8113"),
     "patchbay: port[8080/tcp]"),
    ("a second published port", lambda c: c["services"]["monitor-cache"].update(
        ports=[{"target": 6379, "published": "6379", "host_ip": "", "protocol": "tcp"}]), None,
     "monitor-cache: port[6379/tcp]"),
    ("an alias", None, _edit("patchbay-monitor.container", "alias=librenms", "alias=libre"),
     "monitor: network[default]: compose ('librenms', 'monitor'), unit ('libre', 'monitor')"),
    ("a network", None, _edit("patchbay-monitor-cache.container", "patchbay-engines.network", "patchbay-default.network"),
     "monitor-cache: network[default]"),
    ("internal", None, _edit("patchbay-engines.network", "Internal=true\n", ""),
     "(stack): network[engines].internal: compose True, unit False"),
    ("a dropped capability", None, _edit("patchbay-poller.container", "DropCapability=ALL\n", ""),
     "poller: cap_drop: compose ('ALL',), unit ()"),
    ("no-new-privileges", None, _edit("patchbay.container", "NoNewPrivileges=true\n", ""),
     "patchbay: no_new_privileges: compose True, unit False"),
    ("a group", None, _edit("patchbay-poller.container", "--group-add=30000", "--group-add=30001"),
     "poller: group_add: compose ('30000',), unit ('30001',)"),
    ("a user", lambda c: c["services"]["poller"].update(user="1000"), None,
     "poller: user: compose 1000, unit (none)"),
    ("the entrypoint", None, _edit("patchbay-init.container", "--entrypoint=patchbay", "--entrypoint=sh"),
     "init: entrypoint: compose patchbay, unit sh"),
    ("the command", None, _edit("patchbay-poller.container", "Exec=patchbay poller", "Exec=patchbay web"),
     "poller: argv"),
    ("the stop timeout", None, _edit("patchbay-poller.container", "--stop-timeout=60", "--stop-timeout=10"),
     "poller: stop_timeout: compose 60, unit 10"),
    ("a health check", None, _edit("patchbay-monitor-db.container", "HealthRetries=30", "HealthRetries=3"),
     "monitor-db: healthcheck.retries: compose 30, unit 3"),
    ("a restart policy", None, _edit("patchbay-monitor-cache.container", "Restart=always\n", ""),
     "monitor-cache: restart: compose always, unit no"),
    ("an ordering", None, _edit("patchbay-monitor-poller.container", "After=patchbay-monitor.service\n", ""),
     "monitor-poller: waits_for[monitor]"),
    ("a short image name", None, _edit("patchbay-monitor-db.container", "docker.io/library/mariadb", "mariadb"),
     f"monitor-db: image: compose {_pinned('monitor-db')}, unit (no registry) {_pinned('monitor-db')}"),
    ("a service key", None, _edit("patchbay-monitor-cache.container", "[Service]\n", "[Service]\nUser=root\n"),
     "monitor-cache: unhandled[Service User]"),
    ("a unit key", None, _edit("patchbay-monitor-cache.container", "[Unit]\n", "[Unit]\nConditionPathExists=/x\n"),
     "monitor-cache: unhandled[Unit ConditionPathExists]"),
    ("a missing PartOf", None, _edit("patchbay-monitor-cache.container", "PartOf=patchbay.service\n", ""),
     "monitor-cache: part_of_root: compose True, unit False"),
    ("the stop margin", None, _edit("patchbay-poller.container", "TimeoutStopSec=90", "TimeoutStopSec=61"),
     "poller: stop_timeout_unit_margin: compose 30, unit 1"),
    ("a network key", None, _edit("patchbay-engines.network", "[Network]\n", "[Network]\nSubnet=192.0.2.0/24\n"),
     "(stack): patchbay-engines.network: unhandled key Subnet"),
    ("a volume key", None, _edit("patchbay-data.volume", "[Volume]\n", "[Volume]\nDriver=local\n"),
     "(stack): patchbay-data.volume: unhandled key Driver"),
    ("a compose volume key", lambda c: c["volumes"]["data"].update(driver_opts={"o": "bind"}), None,
     "(stack): volume[data]: compose sets driver_opts"),
    ("a compose network key", lambda c: c["networks"]["engines"].update(ipam={"config": [{"subnet": "192.0.2.0/24"}]}), None,
     "(stack): network[engines]: compose sets ipam"),
    ("a volume", lambda c: c["volumes"].update(extra={}), None, "(stack): volume[extra]"),
    ("a key that the check doesn't read", lambda c: c["services"]["monitor-cache"].update(privileged=True), None,
     "monitor-cache: unhandled[privileged]"),
    ("a unit key that the check doesn't read", None,
     _edit("patchbay-monitor-cache.container", "[Container]\n", "[Container]\nAddDevice=/dev/fuse\n"),
     "monitor-cache: unhandled[AddDevice]"),
    ("a PodmanArgs line", None,
     _edit("patchbay-monitor-cache.container", "[Container]\n", "[Container]\nPodmanArgs=--privileged\n"),
     "unhandled[PodmanArgs --privileged]"),
])
def test_parity_fails_on_a_difference_and_names_the_service_and_field(full, tmp_path, what, compose, unit, want):
    failures = _parity(full, tmp_path, compose, unit)
    assert any(f.startswith(want) or want in f for f in failures), (what, failures)


def test_parity_fails_on_a_service_without_a_unit_and_a_unit_without_a_service(full, tmp_path):
    def add(c):
        c["services"]["extra"] = {**c["services"]["monitor-cache"], "image": "redis:7-alpine"}
    assert "extra: the stack file has this service and the bundle has no unit for it" in \
        _parity(full, tmp_path, add)

    def drop(c):
        del c["services"]["config-backup"]
    assert "config-backup: the bundle has this unit and the stack file has no service for it" in \
        _parity(full, tmp_path, drop)


def test_a_service_in_a_profile_has_no_unit_and_that_is_fine(full, tmp_path):
    def profiled(c):
        c["services"]["debug"] = {"image": "busybox", "profiles": ["debug"]}
    assert _parity(full, tmp_path, profiled) == []

    def has_a_unit(c):
        c["services"]["monitor-cache"]["profiles"] = ["debug"]
    assert any("monitor-cache: has a unit, but its service is in a profile" in f
               for f in _parity(full, tmp_path, has_a_unit))


def test_an_allowed_difference_covers_only_its_exact_values(full, tmp_path):
    # TZ is allowed to be UTC in the file and absent in the unit; another value, or
    # a unit that sets it, is a difference again
    def other_tz(c):
        c["services"]["monitor-cache"]["environment"]["TZ"] = "Europe/Paris"
    assert any(f.startswith("monitor-cache: env[TZ]") for f in _parity(full, tmp_path, other_tz))
    unit_tz = _edit("patchbay-monitor-cache.container", "[Container]\n", "[Container]\nEnvironment=TZ=Europe/Paris\n")
    assert any(f.startswith("monitor-cache: env[TZ]") for f in _parity(full, tmp_path, None, unit_tz))
    # a tag that isn't this release's
    assert any(f.startswith("poller: image") for f in _parity(
        full, tmp_path, None, _edit("patchbay-poller.container", f"patchbay:{TAG}", "patchbay:9.9.9")))


def test_an_allowed_difference_that_no_longer_exists_fails(full, tmp_path):
    extra = parity.ALLOWED + [("monitor-cache", "restart", "no", "always", "a reason")]
    failures = _parity(full, tmp_path, allowed=extra)
    assert failures == ["allowed difference that no longer exists: monitor-cache: restart: no -> always "
                        "(remove it from ALLOWED)"]


def test_every_allowed_difference_has_a_reason(full):
    assert len({a[:2] for a in parity.ALLOWED}) == len(parity.ALLOWED)       # one entry per field
    assert all(len(a[4]) > 40 for a in parity.ALLOWED)


def test_mysql_password_reaches_init_alone(full, tmp_path):
    for name, text in UNITS.items():
        if name.endswith(".container") and name != "patchbay-init.container":
            assert "init.env" not in text and "MYSQL_PASSWORD" not in text, name
    assert _unit("patchbay-init.container")["Container"]["EnvironmentFile"] == ["%E/patchbay/init.env"]
    # the generator refuses it for any other service
    bad = TEMPLATE.read_text().replace(
        f"  monitor-cache:\n    image: {_pinned('monitor-cache')}\n    environment:\n",
        f"  monitor-cache:\n    image: {_pinned('monitor-cache')}\n    environment:\n      "
        "MYSQL_PASSWORD: ${MYSQL_PASSWORD:-}\n", 1)
    assert bad != TEMPLATE.read_text()
    with pytest.raises(ValueError, match="MYSQL_PASSWORD is for init alone"):
        gen.render_bundle(bad)
    # and the parity check fails on a unit that gets it, however it gets it
    for edit in (_edit("patchbay-poller.container", "EnvironmentFile=%E/patchbay/.env",
                       "EnvironmentFile=%E/patchbay/.env\nEnvironmentFile=%E/patchbay/init.env"),
                 _edit("patchbay-poller.container", f"Environment=PATCHBAY_STACK={stack.REVISION}",
                       f"Environment=MYSQL_PASSWORD=x\nEnvironment=PATCHBAY_STACK={stack.REVISION}")):
        assert any("poller: MYSQL_PASSWORD reaches it" in f for f in _parity(full, tmp_path, None, edit))
    assert any("init: must read" in f for f in _parity(
        full, tmp_path, None, _edit("patchbay-init.container", "init.env\n", ".env\n")))
    assert any("ExecStartPre must create" in f for f in _parity(
        full, tmp_path, None, _edit("patchbay-poller.container", "umask 077; ", "")))


def test_the_parity_script_runs_and_fails_with_a_message(full, tmp_path, capsys):
    if not shutil.which("docker"):
        pytest.skip("docker isn't installed")
    assert parity.main([]) == 0
    assert "the bundle matches compose.yaml" in capsys.readouterr().out
    bad = tmp_path / "quadlet"
    shutil.copytree(QUADLET, bad)
    _edit("patchbay.container", ":8113:", ":8114:")(bad)
    assert parity.main(["--quadlet", str(bad)]) == 1
    err = capsys.readouterr().err
    assert "DIFFERS  patchbay: port[8080/tcp]" in err and "ALLOWED" in err


def test_a_unit_makes_the_env_file_it_reads_and_claims_no_4_9_drop_ins():
    for name, text in UNITS.items():
        if name.endswith(".container"):
            f = "init.env" if name == "patchbay-init.container" else ".env"
            pre = _ini(text)["Service"]["ExecStartPre"][0]
            assert f'touch "%E/patchbay/{f}"' in pre and "umask 077;" in pre, name
        header = text.split("[")[0]
        assert "Podman 5.0 and later read a" in header and "Podman 4.9" in header


def test_each_unit_creates_its_missing_networks_at_each_start():
    create = "-/usr/bin/podman network create --ignore "
    default, engines = create + "patchbay-default", create + "--internal patchbay-engines"
    got = {name[:-len(".container")]: [e for e in _ini(text)["Service"]["ExecStartPre"] if "network" in e]
           for name, text in UNITS.items() if name.endswith(".container")}
    assert got["patchbay"] == got["patchbay-poller"] == got["patchbay-config-backup"] == [default]
    assert got["patchbay-monitor-db"] == got["patchbay-monitor-cache"] == [engines]
    assert sorted(got["patchbay-monitor"]) == sorted(got["patchbay-monitor-poller"]) == sorted([default, engines])
    assert got["patchbay-init"] == []


@pytest.mark.parametrize("old, new", [
    ("ExecStartPre=-/usr/bin/podman network create --ignore --internal patchbay-engines\n", ""),
    ("--ignore --internal patchbay-engines", "--ignore patchbay-engines"),
])
def test_parity_fails_when_a_unit_would_not_recreate_a_network_as_it_was(full, tmp_path, old, new):
    failures = _parity(full, tmp_path, None, _edit("patchbay-monitor.container", old, new))
    assert any(f.startswith("monitor: ExecStartPre must create its networks") for f in failures), failures


# --- the debug proxy's forwarder (#339) ---------------------------------------

PROXY_PASSWORD = "test-password-0123456789"
AUTH = b"Authorization: Basic " + base64.b64encode(b"debug:" + PROXY_PASSWORD.encode()) + b"\r\n"


def test_the_proxy_routes_are_the_monitoring_engine_and_nothing_else():
    assert debug_proxy.ROUTES == ((8000, "librenms", 8000),)


async def _free_port() -> int:
    probe = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
    port = probe.sockets[0].getsockname()[1]
    probe.close()
    await probe.wait_closed()
    return port


async def _default_engine(seen: list[bytes], reader, writer):
    data = await reader.readuntil(b"\r\n\r\n")
    m = re.search(rb"(?i)\r\ncontent-length: *([0-9]+)", data)
    if m:
        data += await reader.readexactly(int(m.group(1)))
    seen.append(data)
    writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nhi")
    await writer.drain()
    writer.close()


@contextlib.asynccontextmanager
async def _proxy(engine=None, *, engine_port: int | None = None, lifetime: float | None = None):
    """A proxy whose one route reaches a fake engine (or a dead port); yields
    the proxy's port and the list of what the default engine received."""
    seen: list[bytes] = []
    server = await asyncio.start_server(
        engine or (lambda r, w: _default_engine(seen, r, w)), "127.0.0.1", 0)
    up = server.sockets[0].getsockname()[1] if engine_port is None else engine_port
    listen = await _free_port()
    task = asyncio.create_task(debug_proxy.serve(((listen, "127.0.0.1", up),),
                                                 bind="127.0.0.1", lifetime=lifetime,
                                                 password=PROXY_PASSWORD))
    try:
        for _ in range(100):
            try:
                _, probe = await asyncio.open_connection("127.0.0.1", listen)
                probe.close()
                break
            except OSError:
                await asyncio.sleep(0.05)
        await asyncio.sleep(0.1)          # the probe's pending place comes back
        yield listen, seen
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        server.close()


async def _send(listen: int, request: bytes, *, close_after: bool = False) -> bytes:
    """Send `request` in small pieces, as split reads; return all the answer."""
    reader, writer = await asyncio.open_connection("127.0.0.1", listen)
    request = request.replace(b"@PORT@", str(listen).encode())
    for i in range(0, len(request), 7):
        writer.write(request[i:i + 7])
        await writer.drain()
        await asyncio.sleep(0.001)
    if close_after:
        writer.close()
        return b""
    got = await asyncio.wait_for(reader.read(), 5)
    writer.close()
    return got


def _through_proxy(request: bytes, **kw) -> tuple[bytes, list[bytes]]:
    async def scenario():
        async with _proxy(**kw) as (listen, seen):
            got = await _send(listen, request)
            await asyncio.sleep(0.05)
            return got, seen
    return asyncio.run(scenario())


def _req(host: str | None, extra: bytes = b"", auth: bool = True) -> bytes:
    head = b"GET /nodes.json HTTP/1.1\r\n"
    if host is not None:
        head += b"Host: " + host.encode() + b"\r\n"
    return head + (AUTH if auth else b"") + extra + b"\r\n"


@pytest.mark.parametrize("host", ["localhost:@PORT@", "127.0.0.1:@PORT@", "[::1]:@PORT@",
                                  "LocalHost:@PORT@"])
def test_the_proxy_forwards_a_signed_in_loopback_request_and_the_answer_comes_back(host):
    got, seen = _through_proxy(_req(host))
    assert got.endswith(b"hi") and got.startswith(b"HTTP/1.1 200")
    assert len(seen) == 1 and seen[0].startswith(b"GET /nodes.json HTTP/1.1\r\n")


@pytest.mark.parametrize("auth", [
    None,                                                   # no password
    b"Basic " + base64.b64encode(b"debug:wrong-password"),
    b"Basic " + base64.b64encode(b"admin:" + PROXY_PASSWORD.encode()),
    b"Basic " + base64.b64encode(b"debug:" + PROXY_PASSWORD.encode() + b"x"),
    b"Basic " + base64.b64encode(b"debug:" + PROXY_PASSWORD[:-1].encode()),
    b"Bearer " + PROXY_PASSWORD.encode(),
    b"Basic not base64!",
    b"Basic",
])
def test_the_proxy_forwards_nothing_without_the_password(auth):
    extra = b"" if auth is None else b"Authorization: " + auth + b"\r\n"
    got, seen = _through_proxy(_req("localhost:@PORT@", extra, auth=False))
    assert got.startswith(b"HTTP/1.1 401 ")
    assert b'\r\nWWW-Authenticate: Basic realm="patchbay debug-proxy"' in got
    assert b"docker compose logs debug-proxy" in got
    assert seen == []


def test_the_proxy_wants_exactly_one_authorization():
    got, seen = _through_proxy(_req("localhost:@PORT@", AUTH))
    assert got.startswith(b"HTTP/1.1 401 ") and seen == []


def test_the_password_and_the_hop_by_hop_headers_stay_in_the_proxy():
    got, seen = _through_proxy(_req("localhost:@PORT@", (
        b"Connection: keep-alive, Upgrade\r\nKeep-Alive: timeout=5\r\nUpgrade: websocket\r\n"
        b"Proxy-Authorization: Basic eDp5\r\nTE: trailers\r\nCookie: laravel_session=abc\r\n")))
    assert got.endswith(b"hi")
    forwarded = seen[0].lower()
    assert b"authorization" not in forwarded
    assert base64.b64encode(b"debug:" + PROXY_PASSWORD.encode()).lower() not in forwarded
    for name in (b"keep-alive", b"upgrade", b"\r\nte:"):
        assert name not in forwarded
    assert forwarded.count(b"\r\nconnection:") == 1
    assert forwarded.endswith(b"\r\nconnection: close\r\n\r\n")
    assert b"\r\ncookie: laravel_session=abc\r\n" in forwarded


@pytest.mark.parametrize("auth", [True, False])
@pytest.mark.parametrize("host", [
    "evil.example.net:@PORT@",                         # a rebound name
    "evil.example.net:8888",
    "127.0.0.1",                                       # no port
    "127.0.0.1:1",                                     # another port
    "localhost.example.net:@PORT@",
    None,                                              # no Host
])
def test_the_proxy_refuses_another_host_even_with_the_password(host, auth):
    got, seen = _through_proxy(_req(host, auth=auth))
    assert got.startswith(b"HTTP/1.1 421 ")
    assert seen == []


def test_the_proxy_refuses_two_hosts():
    got, seen = _through_proxy(_req("localhost:@PORT@", b"Host: evil.example.net\r\n"))
    assert got.startswith(b"HTTP/1.1 421 ") and seen == []


@pytest.mark.parametrize("request_bytes", [
    b"GET / HTTP/1.1\r\nX: a\nHost: evil.example.net\r\nHost: localhost:@PORT@\r\n\r\n",
    b"GET / HTTP/1.1\r\nX: a\rHost: evil.example.net\r\nHost: localhost:@PORT@\r\n\r\n",
    b"GET http://evil.example.net/ HTTP/1.1\r\nHost: localhost:@PORT@\r\n" + AUTH + b"\r\n",
    b"GET / HTTP/1.1\r\nHost: localhost:@PORT@\r\n folded: x\r\n" + AUTH + b"\r\n",
    b"POST / HTTP/1.1\r\nHost: localhost:@PORT@\r\n" + AUTH
    + b"Content-Length: 1\r\nContent-Length: 2\r\n\r\nab",
    b"POST / HTTP/1.1\r\nHost: localhost:@PORT@\r\n" + AUTH + b"Content-Length: 1, 1\r\n\r\na",
    b"POST / HTTP/1.1\r\nHost: localhost:@PORT@\r\n" + AUTH + b"Content-Length: -1\r\n\r\n",
])
def test_the_proxy_refuses_a_head_that_could_be_read_two_ways(request_bytes):
    got, seen = _through_proxy(request_bytes)
    assert got.startswith(b"HTTP/1.1 400 ") and seen == []


def test_the_proxy_refuses_a_chunked_body():
    got, seen = _through_proxy(b"POST / HTTP/1.1\r\nHost: localhost:@PORT@\r\n" + AUTH
                               + b"Transfer-Encoding: chunked\r\n\r\n1\r\na\r\n0\r\n\r\n")
    assert got.startswith(b"HTTP/1.1 411 ") and seen == []


@pytest.mark.parametrize("extra", [b"Sec-Fetch-Site: cross-site\r\n",
                                   b"Sec-Fetch-Site: same-site\r\n",
                                   b"Origin: http://evil.example.net\r\n",
                                   b"Origin: null\r\n"])
def test_the_proxy_refuses_a_request_the_browser_calls_cross_site(extra):
    got, seen = _through_proxy(_req("localhost:@PORT@", extra))
    assert got.startswith(b"HTTP/1.1 403 ") and seen == []


def test_the_proxy_forwards_a_same_origin_request():
    got, seen = _through_proxy(_req(
        "localhost:@PORT@", b"Sec-Fetch-Site: same-origin\r\nOrigin: http://localhost:@PORT@\r\n"))
    assert got.endswith(b"hi") and len(seen) == 1


def test_the_proxy_refuses_what_isnt_an_http_request():
    got, seen = _through_proxy(b"hello\r\n\r\n")
    assert got.startswith(b"HTTP/1.1 400 ")
    assert seen == []


def test_the_proxy_forwards_one_request_per_connection_and_its_body_only():
    """A second request behind the first on the same connection never reaches
    the engine: it would pass no check."""
    received: list[bytes] = []

    async def engine(reader, writer):
        received.append(await reader.readuntil(b"\r\n\r\n"))
        received.append(await reader.readexactly(5))
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nhi")
        await writer.drain()
        writer.write_eof()
        received.append(await asyncio.wait_for(reader.read(), 5))   # all that follows
        writer.close()

    request = (b"POST /x HTTP/1.1\r\nHost: localhost:@PORT@\r\n" + AUTH
               + b"Content-Length: 5\r\n\r\nhello"
               + b"GET /nodes.json HTTP/1.1\r\nHost: evil.example.net\r\n\r\n")
    got, _ = _through_proxy(request, engine=engine)
    assert got.endswith(b"hi")
    assert received[0].startswith(b"POST /x HTTP/1.1\r\n") and received[1] == b"hello"
    assert received[2] == b""


def test_the_proxy_answers_431_to_a_head_too_long_to_read():
    got, seen = _through_proxy(_req("localhost:@PORT@", b"Cookie: " + b"a" * 40000 + b"\r\n"))
    assert got.startswith(b"HTTP/1.1 431 ") and seen == []


def test_a_lingering_refusal_doesnt_hold_a_pending_place(monkeypatch):
    monkeypatch.setattr(debug_proxy, "MAX_PENDING", 1)
    monkeypatch.setattr(debug_proxy, "LINGER", 5.0)

    async def scenario():
        async with _proxy() as (listen, seen):
            # refused, and never reads its answer or closes: it lingers
            r, w = await asyncio.open_connection("127.0.0.1", listen)
            w.write(_req("localhost:@PORT@", auth=False).replace(b"@PORT@", str(listen).encode()))
            await w.drain()
            await asyncio.sleep(0.2)
            got = await _send(listen, _req("localhost:@PORT@"))
            w.close()
            return got, seen
    got, seen = asyncio.run(scenario())
    assert got.endswith(b"hi") and len(seen) == 1


def test_the_proxy_drops_a_head_that_never_ends(monkeypatch):
    monkeypatch.setattr(debug_proxy, "HEAD_TIMEOUT", 0.3)
    got, seen = _through_proxy(b"GET / HTTP/1.1\r\nHost: localhost:@PORT@\r\n")
    assert got == b"" and seen == []


def test_the_proxy_answers_502_when_its_engine_is_down(capsys):
    dead = asyncio.run(_free_port())
    got, seen = _through_proxy(_req("localhost:@PORT@"), engine_port=dead)
    assert got.startswith(b"HTTP/1.1 502 ") and seen == []
    assert "can't reach 127.0.0.1" in capsys.readouterr().err


def test_connections_without_a_head_dont_take_the_forwarding_slots(monkeypatch):
    monkeypatch.setattr(debug_proxy, "MAX_CONNECTIONS", 1)
    monkeypatch.setattr(debug_proxy, "MAX_PENDING", 2)

    async def scenario():
        async with _proxy() as (listen, seen):
            idle = await asyncio.open_connection("127.0.0.1", listen)   # sends nothing
            await asyncio.sleep(0.05)
            got = await _send(listen, _req("localhost:@PORT@"))
            idle[1].close()
            return got, seen
    got, seen = asyncio.run(scenario())
    assert got.endswith(b"hi") and len(seen) == 1


def test_the_proxy_closes_a_connection_past_the_pending_limit(monkeypatch):
    monkeypatch.setattr(debug_proxy, "MAX_PENDING", 1)

    async def scenario():
        async with _proxy() as (listen, _):
            idle = await asyncio.open_connection("127.0.0.1", listen)
            await asyncio.sleep(0.05)
            reader, writer = await asyncio.open_connection("127.0.0.1", listen)
            got = await asyncio.wait_for(reader.read(), 2)     # well before HEAD_TIMEOUT
            writer.close()
            idle[1].close()
            return got
    assert asyncio.run(scenario()) == b""


def test_an_answer_that_stops_moving_ends_the_connection(monkeypatch):
    monkeypatch.setattr(debug_proxy, "IDLE_TIMEOUT", 0.3)

    async def engine(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\npart")
        await writer.drain()
        await asyncio.sleep(10)

    start = time.monotonic()
    got, _ = _through_proxy(_req("localhost:@PORT@"), engine=engine)
    assert got.endswith(b"part") and time.monotonic() - start < 4


def test_a_client_that_goes_away_mid_body_closes_the_engine_side():
    closed: list[float] = []

    async def engine(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        with contextlib.suppress(Exception):
            await reader.read()               # until the proxy closes this side
        closed.append(time.monotonic())

    async def scenario():
        async with _proxy(engine) as (listen, _):
            start = time.monotonic()
            await _send(listen, b"POST / HTTP/1.1\r\nHost: localhost:@PORT@\r\n" + AUTH
                        + b"Content-Length: 100\r\n\r\nonly-some", close_after=True)
            for _ in range(60):
                if closed:
                    break
                await asyncio.sleep(0.05)
            return start
    start = asyncio.run(scenario())
    assert closed and closed[0] - start < 3


def test_refusals_reach_the_log_at_most_once_per_interval(capsys):
    async def scenario():
        async with _proxy() as (listen, _):
            for _ in range(5):
                await _send(listen, _req("localhost:@PORT@", auth=False))
    asyncio.run(scenario())
    err = capsys.readouterr().err
    assert err.count("refused a request on :") == 1 and "(401)" in err


def test_each_start_draws_a_new_password_and_logs_it_once(capsys):
    async def scenario():
        listen = await _free_port()
        await asyncio.wait_for(debug_proxy.serve(((listen, "127.0.0.1", 9),),
                                                 bind="127.0.0.1", lifetime=0.2), 5)
    asyncio.run(scenario())
    asyncio.run(scenario())
    out = capsys.readouterr().out
    found = re.findall(r"sign in as user debug with password (\S+) ", out)
    assert len(found) == 2 and found[0] != found[1]
    assert all(re.fullmatch(r"[A-Za-z0-9_-]{22}", p) for p in found)
    assert "stopping after its time limit" in out


def test_the_proxy_ends_on_sigterm():
    import signal
    import sys
    port = asyncio.run(_free_port())
    code = ("from patchbay import debug_proxy\n"
            f"debug_proxy.ROUTES = (({port}, '127.0.0.1', 9),)\n"
            "debug_proxy.BIND = '127.0.0.1'\n"
            "raise SystemExit(debug_proxy.run())")
    proc = subprocess.Popen([sys.executable, "-c", code],
                            env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        lines = [proc.stdout.readline() for _ in range(2)]   # listening, then the password
        assert "sign in as user debug with password " in lines[1], lines
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(10) == 0
    finally:
        if proc.poll() is None:
            proc.kill()


def test_init_says_both_ways_out_when_the_kept_password_differs(tmp_path):
    (tmp_path / "db-password").write_text("s3kr1t-kept")
    said = stack.init(str(tmp_path), "s3kr1t-other")
    assert "s3kr1t" not in said
    assert "remove MYSQL_PASSWORD from .env" in said
    assert "remove the engine-secrets volume" in said


def _link_mounts(monkeypatch, tmp_path, *mounted):
    """Both folders exist, as the image bakes them in; only `mounted` are mounts."""
    from patchbay import managed
    for name in ("link", "link-config-backup"):
        (tmp_path / name).mkdir(exist_ok=True)
    monkeypatch.setattr(managed, "LINK_DIR", str(tmp_path / "link"))
    monkeypatch.setattr(managed, "CONFIG_BACKUP_DIR", str(tmp_path / "link-config-backup"))
    monkeypatch.setattr("os.path.ismount", lambda p: os.path.basename(p) in mounted)
    monkeypatch.setattr(managed, "is_volume", lambda p: os.path.ismount(p))


def test_ops_flags_a_stack_file_without_the_config_backup_link_volume(settings, clean_env, monkeypatch, tmp_path):
    _link_mounts(monkeypatch, tmp_path, "link")
    clean_env.setenv("PATCHBAY_STACK", str(stack.REVISION))
    assert 'lacks the <span class="mono">link-config-backup</span> volume' in _ops()
    _link_mounts(monkeypatch, tmp_path, "link", "link-config-backup")
    assert "link-config-backup" not in _ops()


def test_ops_is_quiet_about_the_volume_without_a_stack_file_or_link(settings, clean_env, monkeypatch, tmp_path):
    _link_mounts(monkeypatch, tmp_path, "link")
    assert "link-config-backup" not in _ops()           # no stack file
    _link_mounts(monkeypatch, tmp_path)
    clean_env.setenv("PATCHBAY_STACK", str(stack.REVISION))
    assert "link-config-backup" not in _ops()           # app-only: no link volume


def test_a_baked_in_link_folder_that_is_not_a_mount_manages_nothing(monkeypatch, tmp_path):
    """The image ships both folders (#465): only a mount makes an engine managed."""
    from patchbay import managed
    _link_mounts(monkeypatch, tmp_path)           # folders exist, nothing mounted
    (tmp_path / "link" / "link.json").write_text("{}")   # even with a file in it
    assert not managed.dir_present()
    assert not managed.dir_present(str(tmp_path / "link-config-backup"))
    assert managed.resolve({}) == ({}, ())
    _link_mounts(monkeypatch, tmp_path, "link")
    assert managed.dir_present()
    assert not managed.dir_present(str(tmp_path / "link-config-backup"))
    assert [m.role for m in managed.resolve({})[1]] == ["monitor"]
    _link_mounts(monkeypatch, tmp_path, "link", "link-config-backup")
    assert [m.role for m in managed.resolve({})[1]] == ["monitor", "config-backup"]
