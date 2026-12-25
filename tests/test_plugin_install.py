"""Runtime installation of collector plugins from a folder of wheels."""

from __future__ import annotations

import os
import shutil
import subprocess
import unittest
import zipfile
from pathlib import Path

from patchbay import plugin_install as pi

ROOT = Path(__file__).resolve().parents[1]


def _need_uv() -> None:
    if not shutil.which("uv"):
        raise unittest.SkipTest("uv isn't installed")


def _result(code: int = 0, stdout: str = "", stderr: str = ""):
    return subprocess.CompletedProcess([], code, stdout, stderr)


def _wheel(out: Path, name: str, version: str, *, deps: tuple[str, ...] = (),
           body: str = "") -> Path:
    path = out / f"{name.replace('-', '_')}-{version}-py3-none-any.whl"
    dist = f"{name.replace('-', '_')}-{version}.dist-info"
    module = name.replace("-", "_")
    metadata = (f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"
                + "".join(f"Requires-Dist: {dep}\n" for dep in deps))
    with zipfile.ZipFile(path, "w") as wheel:
        wheel.writestr(f"{dist}/METADATA", metadata)
        wheel.writestr(f"{dist}/WHEEL",
                       "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\n"
                       "Tag: py3\n")
        wheel.writestr(f"{dist}/RECORD", "")
        wheel.writestr(f"{module}/__init__.py", body or f"VERSION = {version!r}\n")
    return path


def _setup(tmp_path):
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    excludes = tmp_path / "excludes.txt"
    excludes.write_text("patchbay\nhttpx\n", encoding="utf-8")
    _wheel(plugins, "patchbay-example", "1.2.3", deps=("patchbay", "httpx", "helper-lib"))
    _wheel(plugins, "helper-lib", "0.4.0")
    target = tmp_path / "state" / "plugins"
    return plugins, excludes, target


def _runner(calls, code=0, marker="plugin"):
    def run(projects, target, plugins_dir, excludes, timeout):
        calls.append((list(projects), target, plugins_dir, excludes, timeout))
        if code == 0:
            target.mkdir(parents=True, exist_ok=True)
            (target / f"{marker}.py").write_text("ok = 1\n", encoding="utf-8")
        return _result(code, "", "install error" if code else "")
    return run


def _check(code=0, stderr=""):
    def check(project, plugins_dir, timeout):
        return _result(code, "", stderr)
    return check


def test_installs_real_wheels_offline_and_skips_image_libraries(tmp_path, capsys):
    _need_uv()
    plugins, excludes, target = _setup(tmp_path)
    assert pi.install(plugins, target, excludes) is True
    entries = {path.name for path in target.iterdir()}
    assert "patchbay_example" in entries
    assert "helper_lib" in entries
    assert not any(name.startswith("patchbay-") for name in entries)
    assert not any(name.startswith("httpx") for name in entries)
    assert "VERSION = '0.4.0'" in (target / "helper_lib" / "__init__.py").read_text()
    error = capsys.readouterr().err
    assert "installed patchbay-example 1.2.3" in error
    assert "installed helper-lib 0.4.0" in error
    # each start installs fresh
    assert pi.install(plugins, target, excludes) is True
    assert "installed patchbay-example 1.2.3" in capsys.readouterr().err


def test_library_warning_names_plugin_and_library_and_repeats(tmp_path, capsys):
    _need_uv()
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    excludes = tmp_path / "excludes.txt"
    excludes.write_text("patchbay\nhttpx\n", encoding="utf-8")
    _wheel(plugins, "needs-newer", "1.0.0", deps=("httpx>=999",))
    target = tmp_path / "state" / "plugins"
    assert pi.install(plugins, target, excludes) is True
    error = capsys.readouterr().err
    assert "needs-newer" in error
    assert "httpx" in error
    assert "needs a different version of a library than patchbay ships" in error
    # warnings are logged again on every start
    assert pi.install(plugins, target, excludes) is True
    error = capsys.readouterr().err
    assert "needs-newer" in error and "httpx" in error


def test_missing_folder_logs_info_without_touching_a_read_only_parent(tmp_path, capsys):
    target = tmp_path / "readonly" / "state" / "plugins"
    excludes = tmp_path / "excludes.txt"
    excludes.write_text("patchbay\n", encoding="utf-8")
    assert pi.install(tmp_path / "absent", target, excludes) is False
    assert not target.parent.exists()
    error = capsys.readouterr().err
    assert "no plugin wheels" in error
    assert "failed" not in error and "cannot prepare" not in error


def test_source_archives_are_logged_and_other_files_are_ignored(tmp_path, capsys):
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    archive = plugins / "plugin-1.0.tar.gz"
    archive.write_text("not a wheel", encoding="utf-8")
    (plugins / "notes.txt").write_text("read me", encoding="utf-8")
    excludes = tmp_path / "excludes.txt"
    excludes.write_text("patchbay\n", encoding="utf-8")
    target = tmp_path / "state" / "plugins"
    assert pi.install(plugins, target, excludes, check=_check()) is False
    error = capsys.readouterr().err
    assert archive.name in error
    assert "ignoring source archive" in error
    assert "notes.txt" not in error


def test_two_versions_of_one_project_install_the_latest_compatible(tmp_path):
    _need_uv()
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    excludes = tmp_path / "excludes.txt"
    excludes.write_text("patchbay\n", encoding="utf-8")
    _wheel(plugins, "twice", "1.0.0")
    _wheel(plugins, "twice", "2.0.0")
    target = tmp_path / "state" / "plugins"
    assert pi.install(plugins, target, excludes) is True
    assert "VERSION = '2.0.0'" in (target / "twice" / "__init__.py").read_text()


def test_one_bad_wheel_leaves_the_other_working(tmp_path, capsys):
    _need_uv()
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    excludes = tmp_path / "excludes.txt"
    excludes.write_text("patchbay\n", encoding="utf-8")
    _wheel(plugins, "good-plugin", "1.0.0")
    _wheel(plugins, "bad-plugin", "1.0.0", deps=("missing-dependency",))
    target = tmp_path / "state" / "plugins"
    assert pi.install(plugins, target, excludes) is True
    entries = {path.name for path in target.iterdir()}
    assert "good_plugin" in entries
    assert "bad_plugin" not in entries
    error = capsys.readouterr().err
    assert "skipping plugin bad-plugin" in error
    assert "installed plugins" in error
    # the failed plugin is skipped again on the next start
    assert pi.install(plugins, target, excludes) is True
    assert "skipping plugin bad-plugin" in capsys.readouterr().err


def test_removes_plugins_when_the_folder_is_missing_or_empty(tmp_path):
    plugins, excludes, target = _setup(tmp_path)
    assert pi.install(plugins, target, excludes, run=_runner([]), check=_check()) is True
    assert target.is_dir()
    for wheel in plugins.iterdir():
        wheel.unlink()
    assert pi.install(plugins, target, excludes, run=_runner([]), check=_check()) is False
    assert not target.exists()
    shutil.rmtree(plugins)
    assert pi.install(plugins, target, excludes, run=_runner([]), check=_check()) is False


def test_failure_logs_and_clears_the_previous_plugins(tmp_path, capsys):
    plugins, excludes, target = _setup(tmp_path)
    calls = []
    assert pi.install(plugins, target, excludes, run=_runner(calls), check=_check()) is True
    assert (target / "plugin.py").is_file()

    for wheel in plugins.iterdir():
        wheel.unlink()
    _wheel(plugins, "patchbay-example", "9.9.9")
    assert pi.install(plugins, target, excludes, run=_runner(calls, code=1),
                      check=_check()) is False
    assert not target.exists()
    error = capsys.readouterr().err
    assert "install error" in error
    assert "starting without plugins" in error


def test_unreadable_or_invalid_wheels_are_skipped(tmp_path, capsys):
    plugins, excludes, target = _setup(tmp_path)
    (plugins / "broken-1.0-py3-none-any.whl").write_text("not a zip", encoding="utf-8")
    calls = []
    assert pi.install(plugins, target, excludes, run=_runner(calls),
                      check=_check()) is True
    assert "skipping plugin wheel" in capsys.readouterr().err
    assert [call[0] for call in calls] == [["helper-lib"], ["patchbay-example"]]


def test_a_time_limit_starts_without_plugins(tmp_path, capsys):
    plugins, excludes, target = _setup(tmp_path)
    calls = []
    assert pi.install(plugins, target, excludes, run=_runner(calls), check=_check()) is True
    _wheel(plugins, "patchbay-example", "2.0.0")

    def slow(projects, target_dir, plugins_dir, excludes_path, timeout):
        raise subprocess.TimeoutExpired(["uv"], timeout)

    assert pi.install(plugins, target, excludes, run=slow, check=_check()) is False
    assert not target.exists()
    assert "timed out" in capsys.readouterr().err


def test_missing_excludes_starts_without_plugins(tmp_path, capsys):
    plugins, excludes, target = _setup(tmp_path)
    assert pi.install(plugins, target, excludes, run=_runner([]), check=_check()) is True
    excludes.unlink()
    assert pi.install(plugins, target, excludes, run=_runner([]), check=_check()) is False
    assert not target.exists()
    assert "cannot read" in capsys.readouterr().err


def test_the_image_puts_the_writable_plugin_folder_on_site_path():
    text = (ROOT / "Dockerfile").read_text()
    assert "mkdir -m 777 /var/lib/patchbay" in text
    assert "patchbay-plugins.pth" in text
    assert "/app/patchbay-excludes.txt" in text
    assert "apt-get" not in text


def _fake_python(tmp_path: Path, code: str) -> tuple[Path, Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    record = tmp_path / "python-args"
    script = bin_dir / "python"
    script.write_text(
        "#!/bin/sh\n"
        f"printf '%s\\n' \"$@\" > {record}\n"
        f"exit {code}\n",
        encoding="utf-8")
    script.chmod(0o755)
    return bin_dir, record


def _entrypoint_env(tmp_path: Path, code: str = "0", *,
                    plugins: Path | None = None):
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    bin_dir, record = _fake_python(tmp_path, code)
    plugins = plugins or (tmp_path / "plugins")
    target = tmp_path / "state" / "plugins"
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "PATCHBAY_DB": str(data / "patchbay.db"),
        "PATCHBAY_ENV": str(tmp_path / "absent.env"),
        "PATCHBAY_PLUGINS_DIR": str(plugins),
        "PATCHBAY_PLUGINS_TARGET": str(target),
    }
    return env, record, plugins, target


def test_entrypoint_installs_plugins_fresh_and_still_runs_the_command(tmp_path):
    env, record, plugins, target = _entrypoint_env(tmp_path)
    plugins.mkdir()
    target.mkdir(parents=True)
    (target / "old.py").write_text("old", encoding="utf-8")
    result = subprocess.run(
        ["sh", str(ROOT / "docker-entrypoint.sh"), "sh", "-c", "echo ran"],
        capture_output=True, text=True, env=env, cwd=ROOT)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ran"
    assert record.read_text().splitlines() == [
        "-m", "patchbay.plugin_install",
        "--plugins-dir", str(plugins), "--target", str(target)]
    assert not target.exists()


def test_entrypoint_skips_plugins_without_the_folder(tmp_path):
    env, record, _, target = _entrypoint_env(tmp_path)
    target.mkdir(parents=True)
    (target / "old.py").write_text("old", encoding="utf-8")
    result = subprocess.run(
        ["sh", str(ROOT / "docker-entrypoint.sh"), "sh", "-c", "echo ran"],
        capture_output=True, text=True, env=env, cwd=ROOT)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ran"
    assert not record.exists()
    assert not target.exists()


def test_entrypoint_starts_even_when_the_installer_fails(tmp_path):
    env, _, plugins, _ = _entrypoint_env(tmp_path, "1")
    plugins.mkdir()
    result = subprocess.run(
        ["sh", str(ROOT / "docker-entrypoint.sh"), "sh", "-c", "echo ran"],
        capture_output=True, text=True, env=env, cwd=ROOT)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ran"
