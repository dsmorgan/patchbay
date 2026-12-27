"""Runtime installation of collector plugins from a folder of wheels."""

from __future__ import annotations

import os
import shutil
import subprocess
import unittest
import zipfile
from pathlib import Path

import pytest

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
    def check(project, plugins_dir, image, timeout):
        return _result(code, "", stderr)
    return check


def _only_the_record(target: Path) -> None:
    """No plugin is left: only what Settings shows about it."""
    assert [path.name for path in target.iterdir()] == [pi.RECORD]
    assert pi.skipped(target)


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


def test_the_images_library_wins_over_a_wheel_in_the_folder_and_still_warns(tmp_path, capsys):
    """#803: with the newer library in the folder, the check resolved to it, so
    nothing said that the plugin runs with the image's version."""
    _need_uv()
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    excludes = tmp_path / "excludes.txt"
    excludes.write_text("patchbay\nhttpx\n", encoding="utf-8")
    _wheel(plugins, "needs-newer", "1.0.0", deps=("httpx>=999",))
    _wheel(plugins, "fits", "1.0.0", deps=("httpx",))
    _wheel(plugins, "httpx", "999.0")
    target = tmp_path / "state" / "plugins"
    assert pi.install(plugins, target, excludes) is True
    error = capsys.readouterr().err
    assert "plugin needs-newer needs a different version of a library" in error
    assert "plugin fits needs" not in error
    assert "installed httpx" not in error and "not installing httpx" in error
    assert not any(path.name.startswith("httpx") for path in target.iterdir())
    assert pi.skipped(target) == []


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
    _only_the_record(target)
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
    assert [call[0] for call in calls] == [["helper-lib"], ["helper-lib", "patchbay-example"]]


def test_a_damaged_wheel_skips_only_itself(tmp_path, capsys):
    plugins, excludes, target = _setup(tmp_path)
    damaged = _wheel(plugins, "damaged", "1.0")
    name = "damaged-1.0.dist-info/METADATA"
    with zipfile.ZipFile(damaged, "w", zipfile.ZIP_DEFLATED) as wheel:
        wheel.writestr(name, "Name: damaged\n" + "text " * 400)
    data = bytearray(damaged.read_bytes())
    start = 30 + len(name)  # the compressed data follows the local file header
    data[start:start + 12] = b"\xff" * 12
    damaged.write_bytes(data)
    calls = []
    assert pi.install(plugins, target, excludes, run=_runner(calls), check=_check()) is True
    error = capsys.readouterr().err
    assert "skipping plugin wheel" in error and damaged.name in error
    assert [call[0][-1] for call in calls] == ["helper-lib", "patchbay-example"]


def test_a_plugin_that_needs_another_library_version_is_skipped(tmp_path, capsys):
    _need_uv()
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    excludes = tmp_path / "excludes.txt"
    excludes.write_text("patchbay\n", encoding="utf-8")
    _wheel(plugins, "alpha", "1.0", deps=("shared-lib==1.0",))
    _wheel(plugins, "beta", "1.0", deps=("shared-lib==2.0",))
    _wheel(plugins, "gamma", "1.0")
    _wheel(plugins, "shared-lib", "1.0")
    _wheel(plugins, "shared-lib", "2.0")
    target = tmp_path / "state" / "plugins"
    assert pi.install(plugins, target, excludes) is True
    assert pi._installed_versions(target) == {
        "alpha": "1.0", "gamma": "1.0", "shared-lib": "1.0"}
    assert "VERSION = '1.0'" in (target / "shared_lib" / "__init__.py").read_text()
    error = capsys.readouterr().err
    assert "skipping plugin beta" in error
    assert "shared-lib==2.0" in error  # uv's reason
    assert "installed beta" not in error


def test_a_time_limit_starts_without_plugins(tmp_path, capsys):
    plugins, excludes, target = _setup(tmp_path)
    calls = []
    assert pi.install(plugins, target, excludes, run=_runner(calls), check=_check()) is True
    _wheel(plugins, "patchbay-example", "2.0.0")

    def slow(projects, target_dir, plugins_dir, excludes_path, timeout):
        raise subprocess.TimeoutExpired(["uv"], timeout)

    assert pi.install(plugins, target, excludes, run=slow, check=_check()) is False
    _only_the_record(target)
    assert "timed out" in capsys.readouterr().err


def test_missing_excludes_starts_without_plugins(tmp_path, capsys):
    plugins, excludes, target = _setup(tmp_path)
    assert pi.install(plugins, target, excludes, run=_runner([]), check=_check()) is True
    excludes.unlink()
    assert pi.install(plugins, target, excludes, run=_runner([]), check=_check()) is False
    _only_the_record(target)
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


def _entrypoint(tmp_path: Path, code: str = "0", *, tools: dict[str, str] | None = None,
                extra_env: dict[str, str] | None = None):
    """Run a copy of the entrypoint whose two fixed plugin paths are in tmp_path."""
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    bin_dir, record = _fake_python(tmp_path, code)
    for name, body in (tools or {}).items():
        (bin_dir / name).write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        (bin_dir / name).chmod(0o755)
    text = (ROOT / "docker-entrypoint.sh").read_text()
    for line, path in (("plugins_dir=/plugins\n", tmp_path / "plugins"),
                       ("plugins_target=/var/lib/patchbay/plugins\n", _target(tmp_path))):
        assert text.count(line) == 1, f"{line!r} isn't a fixed path in the entrypoint"
        text = text.replace(line, f"{line.split('=')[0]}='{path}'\n")
    script = tmp_path / "entrypoint.sh"
    script.write_text(text, encoding="utf-8")
    result = subprocess.run(
        ["sh", str(script), "sh", "-c", "echo ran"], capture_output=True, text=True, cwd=ROOT,
        env={"PATH": f"{bin_dir}:{os.environ['PATH']}",
             "PATCHBAY_DB": str(data / "patchbay.db"),
             "PATCHBAY_ENV": str(tmp_path / "absent.env"), **(extra_env or {})})
    return result, record


def _target(tmp_path: Path) -> Path:
    return tmp_path / "state" / "plugins"


def _old_plugins(tmp_path: Path) -> Path:
    target = _target(tmp_path)
    target.mkdir(parents=True)
    (target / "old.py").write_text("old", encoding="utf-8")
    return target


def _ran(result) -> None:
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ran"


def test_entrypoint_installs_plugins_fresh_and_still_runs_the_command(tmp_path):
    (tmp_path / "plugins").mkdir()
    target = _old_plugins(tmp_path)
    result, record = _entrypoint(tmp_path)
    _ran(result)
    assert record.read_text().splitlines() == [
        "-m", "patchbay.plugin_install",
        "--plugins-dir", str(tmp_path / "plugins"), "--target", str(target)]
    assert not target.exists()


def test_entrypoint_skips_plugins_without_the_folder(tmp_path):
    target = _old_plugins(tmp_path)
    result, record = _entrypoint(tmp_path)
    _ran(result)
    assert result.stderr == ""
    assert not record.exists()
    assert not target.exists()


def test_entrypoint_starts_even_when_the_installer_fails(tmp_path):
    (tmp_path / "plugins").mkdir()
    result, _ = _entrypoint(tmp_path, "1")
    _ran(result)


def test_entrypoint_deletes_only_its_fixed_plugin_folder(tmp_path):
    text = (ROOT / "docker-entrypoint.sh").read_text()
    assert "PATCHBAY_PLUGINS" not in text
    kept = tmp_path / "kept"
    kept.mkdir()
    (kept / "file").write_text("keep", encoding="utf-8")
    names = ("PATCHBAY_PLUGINS_TARGET", "PATCHBAY_PLUGINS_DIR", "plugins_target", "plugins_dir")
    result, record = _entrypoint(tmp_path, extra_env=dict.fromkeys(names, str(kept)))
    _ran(result)
    assert (kept / "file").is_file()
    assert not record.exists()


def test_entrypoint_deletes_a_folder_without_write_permission(tmp_path):
    target = _old_plugins(tmp_path)
    nested = target / "package"
    nested.mkdir()
    (nested / "old.py").write_text("old", encoding="utf-8")
    nested.chmod(0o500)
    target.chmod(0o500)
    try:
        result, _ = _entrypoint(tmp_path)
        _ran(result)
        assert result.stderr == ""
        assert list(target.parent.iterdir()) == []
    finally:
        for folder in (target, nested):
            if folder.exists():
                folder.chmod(0o700)


def test_entrypoint_removes_a_link_and_leaves_its_folder_alone(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "file").write_text("keep", encoding="utf-8")
    outside.chmod(0o500)
    target = _target(tmp_path)
    target.parent.mkdir()
    target.symlink_to(outside)
    try:
        result, _ = _entrypoint(tmp_path)
        _ran(result)
        assert not target.is_symlink()
        assert outside.stat().st_mode & 0o777 == 0o500
        assert (outside / "file").is_file()
    finally:
        outside.chmod(0o700)


def test_entrypoint_moves_a_folder_it_cannot_delete(tmp_path):
    (tmp_path / "plugins").mkdir()
    target = _old_plugins(tmp_path)
    (target.parent / "plugins.old1").mkdir()
    result, record = _entrypoint(tmp_path, tools={"rm": "exit 1"})
    _ran(result)
    assert not target.exists()
    assert (target.parent / "plugins.old2" / "old.py").is_file()
    assert record.exists()


def test_entrypoint_never_uses_a_folder_that_stays(tmp_path):
    (tmp_path / "plugins").mkdir()
    target = _old_plugins(tmp_path)
    tools = {"rm": "exit 1", "mv": "exit 1"}
    result, record = _entrypoint(tmp_path, tools=tools)
    assert result.returncode == 1
    assert "ran" not in result.stdout
    assert f"cannot clear {target}" in result.stderr
    assert not record.exists()


def test_entrypoint_starts_without_plugins_when_an_empty_folder_stays(tmp_path):
    (tmp_path / "plugins").mkdir()
    _target(tmp_path).mkdir(parents=True)
    result, record = _entrypoint(tmp_path, tools={"rm": "exit 1", "mv": "exit 1"})
    _ran(result)
    assert "starting without plugins" in result.stderr
    assert not record.exists()


def test_each_skipped_wheel_is_recorded_with_its_reason(tmp_path):
    _need_uv()
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    excludes = tmp_path / "excludes.txt"
    excludes.write_text("patchbay\n", encoding="utf-8")
    _wheel(plugins, "good-plugin", "1.0.0")
    _wheel(plugins, "bad-plugin", "1.0.0", deps=("missing-dependency",))
    (plugins / "broken-1.0-py3-none-any.whl").write_text("not a zip", encoding="utf-8")
    (plugins / "source-1.0.tar.gz").write_text("source", encoding="utf-8")
    renamed = _wheel(plugins, "renamed", "1.0.0")
    renamed.rename(plugins / "renamed-1.0.0-py3-none-any (1).whl")
    target = tmp_path / "state" / "plugins"
    assert pi.install(plugins, target, excludes) is True
    why = {entry["file"]: entry["why"] for entry in pi.skipped(target)}
    assert sorted(why) == ["bad_plugin-1.0.0-py3-none-any.whl", "broken-1.0-py3-none-any.whl",
                           "renamed-1.0.0-py3-none-any (1).whl"]
    assert "missing-dependency" in why["bad_plugin-1.0.0-py3-none-any.whl"]
    assert "Using CPython" not in why["bad_plugin-1.0.0-py3-none-any.whl"]
    assert why["renamed-1.0.0-py3-none-any (1).whl"] == pi.BAD_NAME
    assert "can't read this wheel" in why["broken-1.0-py3-none-any.whl"]


def test_a_badly_named_copy_beside_a_good_wheel_is_recorded(tmp_path):
    plugins, excludes, target = _setup(tmp_path)
    shutil.copy(plugins / "helper_lib-0.4.0-py3-none-any.whl", plugins / "helper (1).whl")
    assert pi.install(plugins, target, excludes, run=_runner([]), check=_check()) is True
    assert [entry["file"] for entry in pi.skipped(target)] == ["helper (1).whl"]


@pytest.mark.parametrize("name, good", [
    ("a_b-1.0-py3-none-any.whl", True),
    ("a-1!2.0+local.1-1build-cp313-cp313-manylinux_2_17_x86_64.manylinux2014_x86_64.whl", True),
    ("a-1.0-py2.py3-none-any.whl", True),
    ("a-b-1.0-py3-none-any.whl", False),
    ("a-1.0-py3-none-any(1).whl", False),
    ("a-1.0-py3-none-any copy.whl", False),
    ("a.whl", False),
    ("a-1.0-py3-none-any.WHL", False),
])
def test_wheel_file_names(name, good):
    assert bool(pi.WHEEL_NAME.fullmatch(name)) is good


def test_a_fixed_or_removed_wheel_leaves_no_record(tmp_path):
    plugins, excludes, target = _setup(tmp_path)
    broken = plugins / "broken-1.0-py3-none-any.whl"
    broken.write_text("not a zip", encoding="utf-8")
    assert pi.install(plugins, target, excludes, run=_runner([]), check=_check()) is True
    assert pi.skipped(target)
    broken.unlink()
    assert pi.install(plugins, target, excludes, run=_runner([]), check=_check()) is True
    assert pi.skipped(target) == [] and not (target / pi.RECORD).exists()


def test_a_plugin_cant_leave_its_own_record(tmp_path):
    plugins, excludes, target = _setup(tmp_path)
    forged = '[{"file": "x", "why": "call this number"}]'

    def run(projects, target_dir, plugins_dir, excludes_path, timeout):
        target_dir.mkdir(parents=True, exist_ok=True)
        (target_dir / pi.RECORD).write_text(forged, encoding="utf-8")
        return _result()

    assert pi.install(plugins, target, excludes, run=run, check=_check()) is True
    assert pi.skipped(target) == []


def test_the_time_limit_records_the_wheels_that_it_left_out(tmp_path):
    plugins, excludes, target = _setup(tmp_path)

    def slow(projects, target_dir, plugins_dir, excludes_path, timeout):
        raise subprocess.TimeoutExpired(["uv"], timeout)

    assert pi.install(plugins, target, excludes, run=slow, check=_check()) is False
    assert [entry["why"] for entry in pi.skipped(target)] == [pi.TIMED_OUT] * 2
    assert pi.install(plugins, target, excludes, timeout=0, check=_check()) is False
    assert [entry["why"] for entry in pi.skipped(target)] == [pi.TIMED_OUT] * 2


def test_a_failed_installer_records_that_and_still_exits_cleanly(tmp_path, monkeypatch):
    plugins, excludes, target = _setup(tmp_path)

    def broken(*args):
        raise RuntimeError("boom")

    monkeypatch.setattr(pi, "_install", broken)
    assert pi.main(["--plugins-dir", str(plugins), "--target", str(target),
                    "--excludes", str(excludes)]) == 0
    assert [entry["why"] for entry in pi.skipped(target)] == ["Installing plugins failed: boom"]


def test_a_record_that_cant_be_written_changes_nothing_else(tmp_path, monkeypatch, capsys):
    plugins, excludes, target = _setup(tmp_path)

    def full(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(pi.json, "dump", full)
    (plugins / "broken-1.0-py3-none-any.whl").write_text("not a zip", encoding="utf-8")
    assert pi.install(plugins, target, excludes, run=_runner([]), check=_check()) is True
    assert "could not record" in capsys.readouterr().err
    assert pi.skipped(target) == []


def test_recorded_text_is_short_printable_and_without_urls():
    entry = pi._entry("a\u202e\udcff\n.whl",
                      "see https://user:secret@pkg.example.net/x?token=secret now " + "x" * 9999)
    assert entry["file"] == "a .whl"
    assert entry["why"].startswith("see (a URL) now x")
    assert len(entry["why"]) == pi.WHY_CHARS and "secret" not in entry["why"]


def test_a_long_list_is_cut_and_says_so(tmp_path):
    pi._write_record(tmp_path, [pi._entry(f"{n}.whl", "no") for n in range(100)])
    entries = pi.skipped(tmp_path)
    assert len(entries) == pi.RECORD_ENTRIES and entries[-1]["file"] == "71 more"


@pytest.mark.parametrize("text", [
    "not json", "{}", "3", "[1, null]", '[{"file": 1, "why": "x"}]', "[" * 100_000,
    "[" + " " * pi.RECORD_BYTES + "]",
])
def test_a_bad_record_reads_as_nothing(tmp_path, text):
    (tmp_path / pi.RECORD).write_text(text, encoding="utf-8")
    assert pi.skipped(tmp_path) == []


@pytest.mark.parametrize("wheel, listed", [(True, []), (False, ["dist-1.0.tar.gz", "dist.zip"])])
def test_source_archives_are_listed_only_without_a_usable_wheel(tmp_path, capsys, wheel, listed):
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    excludes = tmp_path / "excludes.txt"
    excludes.write_text("patchbay\n", encoding="utf-8")
    for name in ("dist-1.0.tar.gz", "dist.zip"):
        (plugins / name).write_text("source", encoding="utf-8")
    if wheel:
        _wheel(plugins, "dist", "1.0")
    target = tmp_path / "state" / "plugins"
    pi.install(plugins, target, excludes, run=_runner([]), check=_check())
    assert [entry["file"] for entry in pi.skipped(target)] == listed
    assert capsys.readouterr().err.count("ignoring source archive") == 2


@pytest.mark.parametrize("failure", ["timeout", "error"])
def test_a_library_that_is_installed_already_is_not_listed(tmp_path, failure):
    plugins, excludes, target = _setup(tmp_path)    # helper-lib sorts before the plugin
    _wheel(plugins, "zz-late", "1.0")
    _wheel(plugins, "zz-lib", "1.0")

    def run(projects, target_dir, plugins_dir, excludes_path, timeout):
        if projects[-1] == "helper-lib":
            return _result()
        if projects[-1] == "patchbay-example":     # installs a library that sorts after it
            for name in ("helper_lib", "zz_lib"):
                info = target_dir / f"{name}-1.0.dist-info"
                info.mkdir(parents=True)
                (info / "METADATA").write_text(f"Name: {name}\nVersion: 1.0\n")
            return _result()
        if failure == "timeout":
            raise subprocess.TimeoutExpired(["uv"], timeout)
        return _result(1, "", "error: no")

    assert pi.install(plugins, target, excludes, run=run, check=_check()) is True
    assert [entry["file"] for entry in pi.skipped(target)] == ["zz_late-1.0-py3-none-any.whl"]


def test_a_wheel_for_another_machine_says_so_in_one_sentence(tmp_path):
    _need_uv()
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    excludes = tmp_path / "excludes.txt"
    excludes.write_text("patchbay\n", encoding="utf-8")

    def retag(name, tag, **kwargs):
        wheel = _wheel(plugins, name, "1.0", **kwargs)
        wheel.rename(plugins / wheel.name.replace("py3-none-any", tag))

    _wheel(plugins, "good-plugin", "1.0")
    retag("other-arch", "py3-none-win_amd64")
    retag("other-python", "cp27-cp27m-win32")
    _wheel(plugins, "needs-it", "1.0", deps=("other-arch",))
    target = tmp_path / "state" / "plugins"
    assert pi.install(plugins, target, excludes) is True
    why = {entry["file"].split("-")[0]: entry["why"] for entry in pi.skipped(target)}
    assert why["other_arch"] == why["other_python"] == pi.OTHER_MACHINE
    # the plugin that needs it keeps uv's reason
    assert "other-arch" in why["needs_it"] and why["needs_it"] != pi.OTHER_MACHINE


def test_a_missing_library_is_named_beside_an_old_wheel_for_another_python(tmp_path):
    _need_uv()
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    excludes = tmp_path / "excludes.txt"
    excludes.write_text("patchbay\n", encoding="utf-8")
    old = _wheel(plugins, "plug", "1.0")
    old.rename(plugins / old.name.replace("py3-none-any", "cp27-cp27m-win32"))
    _wheel(plugins, "plug", "2.0", deps=("nope",))
    target = tmp_path / "state" / "plugins"
    assert pi.install(plugins, target, excludes) is False
    [entry] = pi.skipped(target)
    assert "nope" in entry["why"] and entry["why"] != pi.OTHER_MACHINE


def test_a_plugin_that_broke_off_partway_is_listed(tmp_path):
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    _wheel(plugins, "plug", "1.0")
    excludes = tmp_path / "excludes.txt"
    excludes.write_text("patchbay\n", encoding="utf-8")
    target = tmp_path / "state" / "plugins"

    def full_disk(projects, folder, *rest):
        info = folder / "plug-1.0.dist-info"
        info.mkdir(parents=True)
        (info / "METADATA").write_text("Metadata-Version: 2.1\nName: plug\nVersion: 1.0\n")
        return _result(2, "", "error: Failed to install: No space left")

    assert pi.install(plugins, target, excludes, run=full_disk) is False
    assert [entry["file"] for entry in pi.skipped(target)] == ["plug-1.0-py3-none-any.whl"]


def test_uvs_progress_lines_are_not_part_of_the_reason():
    full = ("Using CPython 3.13 interpreter at: /x\nResolved 1 package in 3ms\n"
            "Prepared 1 package in 9ms\nerror: Failed to install\n  cause: No space left")
    assert pi._uv_reason(_result(2, "", full)) == "Failed to install: No space left"
