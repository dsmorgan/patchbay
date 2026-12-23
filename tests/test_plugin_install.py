"""Runtime installation of collector plugins from plugins.requirements."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from patchbay import plugin_install as pi

ROOT = Path(__file__).resolve().parents[1]


def _result(code: int = 0, stdout: str = "", stderr: str = ""):
    return subprocess.CompletedProcess([], code, stdout, stderr)


def _runner(calls, code=0, marker="plugin"):
    def run(requirements, target, constraints, root):
        calls.append((requirements, target, constraints, root))
        if code == 0:
            (target / f"{marker}.py").write_text("ok = 1\n", encoding="utf-8")
        return _result(code, "", "install error" if code else "")
    return run


def _setup(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    requirements = data / pi.REQUIREMENTS_NAME
    requirements.write_text("patchbay-example==1.2.3\n", encoding="utf-8")
    constraints = tmp_path / "constraints.txt"
    constraints.write_text("httpx==0.29.0\n", encoding="utf-8")
    return data, requirements, constraints


def test_installs_once_and_reinstalls_when_inputs_change(tmp_path):
    data, requirements, constraints = _setup(tmp_path)
    calls = []
    assert pi.install(data, constraints, run=_runner(calls)) is True
    site = data / "plugins" / "site"
    assert (site / "plugin.py").is_file()
    assert (data / "plugins" / ".stamp").is_file()
    assert len(calls) == 1
    assert calls[0][0] == requirements
    assert calls[0][1].parent == data / "plugins"
    assert not calls[0][1].exists()     # the build directory became site

    assert pi.install(data, constraints, run=_runner(calls)) is False
    assert len(calls) == 1

    constraints.write_text("httpx==0.29.1\n", encoding="utf-8")
    assert pi.install(data, constraints, run=_runner(calls)) is True
    assert len(calls) == 2

    requirements.write_text("patchbay-example==1.2.4\n", encoding="utf-8")
    assert pi.install(data, constraints, run=_runner(calls)) is True
    assert len(calls) == 3


def test_removes_plugins_when_requirements_are_empty_or_absent(tmp_path):
    data, requirements, constraints = _setup(tmp_path)
    calls = []
    assert pi.install(data, constraints, run=_runner(calls)) is True
    site = data / "plugins" / "site"

    requirements.write_text("# nothing installed anymore\n\n", encoding="utf-8")
    assert pi.install(data, constraints, run=_runner(calls)) is True
    assert not site.exists()
    assert not (data / "plugins" / ".stamp").exists()

    assert pi.install(data, constraints, run=_runner(calls)) is False
    assert len(calls) == 1


def test_failure_keeps_the_previous_install_and_continues(tmp_path, capsys):
    data, requirements, constraints = _setup(tmp_path)
    calls = []
    assert pi.install(data, constraints, run=_runner(calls)) is True
    site = data / "plugins" / "site"
    stamp = (data / "plugins" / ".stamp").read_text(encoding="utf-8")

    requirements.write_text("patchbay-example==9.9.9\n", encoding="utf-8")
    assert pi.install(data, constraints, run=_runner(calls, code=1)) is False
    assert (site / "plugin.py").is_file()
    assert (data / "plugins" / ".stamp").read_text(encoding="utf-8") == stamp
    assert "keeping the previous plugins" in capsys.readouterr().err
    assert not list((data / "plugins").glob("site.new.*"))


def test_first_failure_leaves_no_partial_install(tmp_path, capsys):
    data, requirements, constraints = _setup(tmp_path)
    assert pi.install(data, constraints, run=_runner([], code=1)) is False
    assert not (data / "plugins" / "site").exists()
    assert not (data / "plugins" / ".stamp").exists()
    assert "install error" in capsys.readouterr().err


def test_uv_gets_the_plugin_cache_and_a_writable_home(tmp_path):
    env = pi._uv_env(tmp_path)
    assert env["UV_CACHE_DIR"] == str(tmp_path / "cache")
    assert env["HOME"] == str(tmp_path)


def test_entrypoint_installs_plugins_and_puts_them_on_pythonpath(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    (data / pi.REQUIREMENTS_NAME).write_text("patchbay-example==1.2.3\n", encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_uv = bin_dir / "uv"
    fake_uv.write_text(
        "#!/bin/sh\n"
        "target=\n"
        "while [ $# -gt 0 ]; do\n"
        "  case $1 in --target) target=$2; shift 2 ;; *) shift ;; esac\n"
        "done\n"
        "mkdir -p \"$target\"\n"
        "printf 'ok = 1\\n' > \"$target/plugin_marker.py\"\n",
        encoding="utf-8")
    fake_uv.chmod(0o755)
    env = {
        "PATH": os.environ["PATH"],
        "PYTHONPATH": str(ROOT / "src"),
        "PATCHBAY_DB": str(data / "patchbay.db"),
        "PATCHBAY_ENV": str(tmp_path / "absent.env"),
        "PATCHBAY_PYTHON": sys.executable,
        "PATCHBAY_UV": str(fake_uv),
    }
    result = subprocess.run(
        ["sh", str(ROOT / "docker-entrypoint.sh"), sys.executable, "-c",
         "import os, plugin_marker; print(os.environ['PYTHONPATH']); print(plugin_marker.ok)"],
        capture_output=True, text=True, env=env, cwd=ROOT)
    assert result.returncode == 0, result.stderr
    lines = result.stdout.strip().splitlines()
    assert lines == [f"{data / 'plugins' / 'site'}:{ROOT / 'src'}", "1"]
