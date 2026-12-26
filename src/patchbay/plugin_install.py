"""Install container plugins from a mounted folder of wheels.

Operators mount a read-only folder of wheels at ``/plugins``. This module runs
in the container entrypoint as any user, before the web UI or poller starts,
and installs the wheels offline into a fresh directory inside the container.
A ``.pth`` file in the image's site-packages names that directory, so
patchbay's own libraries come first and ``docker exec`` sees the plugins too.
Nothing here runs in an ordinary checkout or for an install without wheels.

The entrypoint deletes the previous plugin folder before starting Python and
runs this module only when ``/plugins`` is present, so every start installs
fresh. Plugins are added one at a time, each together with those already
installed: a bad wheel, or a plugin that needs another version of a library
than an installed plugin does, is skipped and the others keep working. The
image's own packages (including patchbay itself) are passed to uv's
``--excludes``, so a plugin may depend on them and still stays at the versions
the image shipped with. A dry-run uv install without the excludes then checks
those dependency requirements against the image's versions and logs a warning
naming the plugin and the library when one needs another version.

Installation is fail-open: an unreadable wheel, a failed dependency, or a time
limit logs the error and starts patchbay without the plugins that didn't
install. Installed versions and ignored source archives are logged.
"""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
import time
import zipfile
from collections.abc import Callable
from pathlib import Path

DEFAULT_PLUGINS_DIR = Path("/plugins")
DEFAULT_TARGET = Path("/var/lib/patchbay/plugins")
DEFAULT_EXCLUDES = Path("/app/patchbay-excludes.txt")
DEFAULT_TIMEOUT = 120.0
DEFAULT_UV = "uv"
SOURCE_ARCHIVES = (".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz", ".txz", ".tar", ".zip")

Runner = Callable[[list[str], Path, Path, Path, float], subprocess.CompletedProcess[str]]
Checker = Callable[[str, Path, float], subprocess.CompletedProcess[str]]


def _normalize(name: str) -> str:
    """PEP 503 project name, which uv accepts in place of a wheel path."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _wheel_project(path: Path) -> str:
    """The project name inside a wheel's metadata."""
    with zipfile.ZipFile(path) as wheel:
        metadata = [name for name in wheel.namelist()
                    if name.endswith(".dist-info/METADATA") and name.count("/") == 1]
        if not metadata:
            raise ValueError("no .dist-info/METADATA")
        text = wheel.read(sorted(metadata)[0]).decode("utf-8", "replace")
    for line in text.splitlines():
        if line.lower().startswith("name:"):
            name = line.split(":", 1)[1].strip()
            if name:
                return _normalize(name)
    raise ValueError("no Name in METADATA")


def _discover(plugins_dir: Path) -> list[str]:
    """Wheel projects in the folder, sorted by normalized project name.

    Several wheels of one project (different versions or architectures) share
    the project name; uv picks the compatible wheel. Unreadable or invalid
    wheels and ignored source archives are logged; other non-wheel files are
    ignored without a message.
    """
    projects: set[str] = set()
    for path in sorted(plugins_dir.iterdir(), key=lambda item: item.name):
        if path.suffix.lower() != ".whl":
            if path.name.lower().endswith(SOURCE_ARCHIVES):
                print(f"patchbay: ignoring source archive {path.name}; "
                      "build a wheel from it instead", file=sys.stderr)
            continue
        try:
            projects.add(_wheel_project(path))
        except Exception as error:  # a damaged file can raise nearly anything, such as zlib.error
            print(f"patchbay: skipping plugin wheel {path}: {error}", file=sys.stderr)
    return sorted(projects)


def _run_uv(projects: list[str], target: Path, plugins_dir: Path,
            excludes: Path, timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [DEFAULT_UV, "pip", "install", "--python", sys.executable, "--target", str(target),
         "--no-index", "--find-links", str(plugins_dir), "--offline", "--no-build",
         "--no-cache", "--no-progress", "--no-python-downloads",
         "--excludes", str(excludes), *projects],
        capture_output=True, text=True, check=False, timeout=timeout)


def _check_uv(project: str, plugins_dir: Path,
              timeout: float) -> subprocess.CompletedProcess[str]:
    """Resolve one plugin against the image's installed libraries, without changes."""
    return subprocess.run(
        [DEFAULT_UV, "pip", "install", "--python", sys.executable, "--dry-run",
         "--no-index", "--find-links", str(plugins_dir), "--offline", "--no-build",
         "--no-cache", "--no-progress", "--no-python-downloads", project],
        capture_output=True, text=True, check=False, timeout=timeout)


def _remove(path: Path) -> None:
    try:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        elif path.exists() or path.is_symlink():
            path.unlink()
    except OSError as error:
        print(f"patchbay: could not remove {path}: {error}", file=sys.stderr)


def _output(result: subprocess.CompletedProcess[str]) -> str:
    return "\n".join(part for part in (result.stdout, result.stderr) if part).strip()


def _describe_failure(prefix: str, result: subprocess.CompletedProcess[str]) -> str:
    output = _output(result)
    return f"patchbay: {prefix}:\n{output}" if output else f"patchbay: {prefix}"


def _installed_versions(target: Path) -> dict[str, str]:
    """Project name to version from the dist-info written into the plugin folder."""
    versions: dict[str, str] = {}
    if not target.is_dir():
        return versions
    for metadata in target.glob("*.dist-info/METADATA"):
        name = version = ""
        try:
            for line in metadata.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.lower().startswith("name:") and not name:
                    name = line.split(":", 1)[1].strip()
                elif line.lower().startswith("version:") and not version:
                    version = line.split(":", 1)[1].strip()
                if name and version:
                    break
        except OSError:
            continue
        if name and version:
            versions[_normalize(name)] = version
    return versions


def _warn_library_versions(projects: list[str], plugins_dir: Path,
                           check: Checker, timeout: float) -> None:
    """Warn when a plugin needs a library at a different version than the image ships."""
    for project in sorted(projects):
        try:
            result = check(project, plugins_dir, timeout)
        except subprocess.TimeoutExpired:
            print(f"patchbay: dependency check timed out for plugin {project}",
                  file=sys.stderr)
            continue
        except Exception as error:
            print(f"patchbay: could not check plugin {project} dependencies: {error}",
                  file=sys.stderr)
            continue
        if result.returncode != 0:
            output = _output(result)
            print(f"patchbay: plugin {project} needs a different version of a library "
                  "than patchbay ships"
                  + (f":\n{output}" if output else ""), file=sys.stderr)


def install(plugins_dir: Path = DEFAULT_PLUGINS_DIR, target: Path = DEFAULT_TARGET,
            excludes_path: Path = DEFAULT_EXCLUDES, timeout: float = DEFAULT_TIMEOUT,
            run: Runner = _run_uv, check: Checker = _check_uv) -> bool:
    """Install the wheels mounted at ``plugins_dir`` fresh into ``target``.

    Returns whether any plugin installed. A failure logs its error, leaves out
    the plugin that failed, and does not raise: patchbay must still start.
    """
    plugins_dir, target, excludes_path = Path(plugins_dir), Path(target), Path(excludes_path)
    _remove(target)

    if not plugins_dir.exists():
        print(f"patchbay: no plugin wheels in {plugins_dir}; starting without plugins",
              file=sys.stderr)
        return False
    if not plugins_dir.is_dir():
        print(f"patchbay: {plugins_dir} is not a folder; starting without plugins",
              file=sys.stderr)
        return False
    try:
        names = _discover(plugins_dir)
    except OSError as error:
        print(f"patchbay: cannot read {plugins_dir}; starting without plugins: "
              f"{error}", file=sys.stderr)
        return False
    if not names:
        print(f"patchbay: no plugin wheels in {plugins_dir}; starting without plugins",
              file=sys.stderr)
        return False
    try:
        excludes_path.read_bytes()
    except OSError as error:
        print(f"patchbay: cannot read {excludes_path}; starting without plugins: "
              f"{error}", file=sys.stderr)
        return False

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        print(f"patchbay: cannot prepare {target.parent} for plugins; starting without "
              f"plugins: {error}", file=sys.stderr)
        return False

    print(f"patchbay: installing plugins from {plugins_dir}", file=sys.stderr)
    deadline = time.monotonic() + timeout
    installed: list[str] = []
    for project in names:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            print("patchbay: plugin installation timed out; skipping the rest",
                  file=sys.stderr)
            break
        try:
            # naming the installed ones too makes uv refuse a conflicting library
            # instead of replacing it
            result = run([*installed, project], target, plugins_dir, excludes_path, remaining)
        except subprocess.TimeoutExpired:
            print(f"patchbay: plugin {project} timed out; skipping it", file=sys.stderr)
            break
        except Exception as error:
            print(f"patchbay: plugin {project} failed; skipping it: {error}",
                  file=sys.stderr)
            continue
        if result.returncode == 0:
            installed.append(project)
        else:
            print(_describe_failure(f"skipping plugin {project}", result),
                  file=sys.stderr)

    if not installed:
        print("patchbay: no plugin installed; starting without plugins", file=sys.stderr)
        _remove(target)
        return False

    versions = _installed_versions(target)
    for project in installed:
        version = versions.get(project)
        if version:
            print(f"patchbay: installed {project} {version}", file=sys.stderr)
        else:
            print(f"patchbay: installed {project}", file=sys.stderr)
    print(f"patchbay: installed plugins from {plugins_dir}", file=sys.stderr)
    _warn_library_versions(installed, plugins_dir, check, timeout)
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plugins-dir", default=DEFAULT_PLUGINS_DIR, type=Path)
    parser.add_argument("--target", default=DEFAULT_TARGET, type=Path)
    parser.add_argument("--excludes", default=DEFAULT_EXCLUDES, type=Path)
    parser.add_argument("--timeout", default=DEFAULT_TIMEOUT, type=float)
    args = parser.parse_args(argv)
    try:
        install(args.plugins_dir, args.target, args.excludes, args.timeout)
    except Exception as error:
        print(f"patchbay: plugin installation failed; starting without plugins: "
              f"{error}", file=sys.stderr)
        try:
            _remove(args.target)
        except Exception as cleanup_error:
            print(f"patchbay: could not clear old plugins: {cleanup_error}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
