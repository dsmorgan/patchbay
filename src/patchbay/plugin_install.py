"""Install container plugins from a mounted folder of wheels.

Operators mount a read-only folder of wheels at ``/plugins``. This module runs
in the container entrypoint as any user, before the web UI or poller starts,
and installs the wheels offline into a writable directory inside the
container. A ``.pth`` file in the image's site-packages names that directory,
so patchbay's own libraries come first and ``docker exec`` sees the plugins
too. Nothing here runs in an ordinary checkout or for an install without
wheels.

The image's own packages (including patchbay itself) are passed to uv's
``--excludes``, so a plugin may depend on them and still stays at the versions
the image shipped with. A dry-run uv install without the excludes then checks
those dependency requirements against the image's versions and logs a warning
naming the plugin and the library when one asks for something newer.

Installation is fail-open: an unreadable wheel, a failed dependency, or a time
limit logs the error and starts patchbay without the plugins (or with the
wheels that did install, when any did). Failed wheels and library warnings are
logged again on every start, even when the installed set is already current.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from collections.abc import Callable
from pathlib import Path

STAMP_VERSION = "2"
DEFAULT_PLUGINS_DIR = Path("/plugins")
DEFAULT_TARGET = Path("/var/lib/patchbay/plugins")
DEFAULT_EXCLUDES = Path("/app/patchbay-excludes.txt")
DEFAULT_TIMEOUT = 120.0
DEFAULT_UV = "uv"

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


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1 << 16), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _discover(plugins_dir: Path) -> dict[str, list[tuple[str, str]]]:
    """Wheel projects in the folder, keyed by normalized project name.

    Several wheels of one project (different versions or architectures) share
    an entry; uv gets the project name once and picks the compatible wheel.
    Unreadable or invalid wheels are logged and skipped. Non-wheel files are
    ignored without a message.
    """
    projects: dict[str, list[tuple[str, str]]] = {}
    for path in sorted(plugins_dir.iterdir(), key=lambda item: item.name):
        if path.suffix.lower() != ".whl":
            continue
        try:
            project = _wheel_project(path)
            digest = _sha256(path)
        except (OSError, zipfile.BadZipFile, ValueError, KeyError) as error:
            print(f"patchbay: skipping plugin wheel {path}: {error}", file=sys.stderr)
            continue
        projects.setdefault(project, []).append((path.name, digest))
    return projects


def _fingerprint(projects: dict[str, list[tuple[str, str]]], excludes: bytes) -> str:
    """The inputs that determine the installed plugin set."""
    h = hashlib.sha256()
    for part in (STAMP_VERSION.encode(), sys.version.encode(), excludes):
        h.update(len(part).to_bytes(8, "big"))
        h.update(part)
    for project in sorted(projects):
        name = project.encode()
        h.update(len(name).to_bytes(8, "big"))
        h.update(name)
        for filename, digest in projects[project]:
            for part in (filename.encode(), digest.encode()):
                h.update(len(part).to_bytes(8, "big"))
                h.update(part)
    return h.hexdigest()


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


def _cleanup_stale(state: Path, target: Path) -> None:
    old = state / f".{target.name}.old"
    if not target.exists() and old.exists():
        old.rename(target)
    if not state.exists():
        return
    prefixes = (f".{target.name}.new.", f".{target.name}.probe.")
    for path in state.iterdir():
        if path.name == old.name or path.name.startswith(prefixes):
            _remove(path)


def _stamp_read(stamp: Path) -> str:
    try:
        return stamp.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _stamp_write(stamp: Path, value: str) -> None:
    tmp = stamp.with_name(stamp.name + ".tmp")
    tmp.write_text(value + "\n", encoding="utf-8")
    tmp.replace(stamp)


def _output(result: subprocess.CompletedProcess[str]) -> str:
    return "\n".join(part for part in (result.stdout, result.stderr) if part).strip()


def _describe_failure(prefix: str, result: subprocess.CompletedProcess[str]) -> str:
    output = _output(result)
    return f"patchbay: {prefix}:\n{output}" if output else f"patchbay: {prefix}"


def _installed_projects(target: Path) -> set[str]:
    """Project names whose dist-info is present in the installed plugin folder."""
    names: set[str] = set()
    if not target.is_dir():
        return names
    for metadata in target.glob("*.dist-info/METADATA"):
        try:
            for line in metadata.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.lower().startswith("name:"):
                    name = line.split(":", 1)[1].strip()
                    if name:
                        names.add(_normalize(name))
                    break
        except OSError:
            continue
    return names


def _probe(projects: list[str], state: Path, target: Path, plugins_dir: Path,
           excludes: Path, timeout: float, run: Runner) -> list[str]:
    """Try each project alone, so one bad wheel does not hide the good ones."""
    good: list[str] = []
    deadline = time.monotonic() + timeout
    for project in projects:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            print("patchbay: plugin installation timed out; skipping the rest",
                  file=sys.stderr)
            break
        probe = Path(tempfile.mkdtemp(prefix=f".{target.name}.probe.", dir=state))
        try:
            result = run([project], probe, plugins_dir, excludes, remaining)
            if result.returncode == 0:
                good.append(project)
            else:
                print(_describe_failure(f"skipping plugin {project}", result),
                      file=sys.stderr)
        except subprocess.TimeoutExpired:
            print(f"patchbay: plugin {project} took too long; skipping it",
                  file=sys.stderr)
        except Exception as error:
            print(f"patchbay: plugin {project} failed; skipping it: {error}",
                  file=sys.stderr)
        finally:
            _remove(probe)
    return good


def _warn_library_versions(projects: list[str], plugins_dir: Path,
                           check: Checker, timeout: float) -> None:
    """Warn when a plugin asks for a library newer than the image ships."""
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
            print(f"patchbay: plugin {project} needs a library newer than patchbay ships"
                  + (f":\n{output}" if output else ""), file=sys.stderr)


def install(plugins_dir: Path = DEFAULT_PLUGINS_DIR, target: Path = DEFAULT_TARGET,
            excludes_path: Path = DEFAULT_EXCLUDES, timeout: float = DEFAULT_TIMEOUT,
            run: Runner = _run_uv, check: Checker = _check_uv) -> bool:
    """Install the wheels mounted at ``plugins_dir`` into ``target``.

    Returns whether the installed set changed. A failure logs its error, clears
    the installed set, and does not raise: patchbay must still start.
    """
    plugins_dir, target, excludes_path = Path(plugins_dir), Path(target), Path(excludes_path)
    state = target.parent
    stamp = state / f"{target.name}.stamp"

    if not plugins_dir.exists():
        projects: dict[str, list[tuple[str, str]]] = {}
    elif not plugins_dir.is_dir():
        print(f"patchbay: {plugins_dir} is not a folder; starting without plugins",
              file=sys.stderr)
        projects = {}
    else:
        try:
            projects = _discover(plugins_dir)
        except OSError as error:
            print(f"patchbay: cannot read {plugins_dir}; starting without plugins: "
                  f"{error}", file=sys.stderr)
            projects = {}

    if not projects:
        print(f"patchbay: no plugin wheels in {plugins_dir}; starting without plugins",
              file=sys.stderr)
        changed = target.exists() or stamp.exists()
        if changed:
            try:
                state.mkdir(parents=True, exist_ok=True)
                with open(state / f".{target.name}.lock", "a+") as lock_file:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                    _cleanup_stale(state, target)
                    _remove(target)
                    _remove(stamp)
            except OSError as error:
                print(f"patchbay: could not clear old plugins: {error}", file=sys.stderr)
        return changed

    try:
        state.mkdir(parents=True, exist_ok=True)
        lock_fd = os.open(state / f".{target.name}.lock", os.O_CREAT | os.O_RDWR, 0o666)
    except OSError as error:
        print(f"patchbay: cannot prepare {state} for plugins; starting without "
              f"plugins: {error}", file=sys.stderr)
        return False
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        _cleanup_stale(state, target)
        try:
            excludes = excludes_path.read_bytes()
        except OSError as error:
            print(f"patchbay: cannot read {excludes_path}; starting without plugins: "
                  f"{error}", file=sys.stderr)
            _remove(target)
            _remove(stamp)
            return False

        projects = dict(sorted(projects.items()))
        names = list(projects)
        fingerprint = _fingerprint(projects, excludes)
        if target.is_dir() and _stamp_read(stamp) == fingerprint:
            installed = _installed_projects(target)
            failed = [name for name in names if name not in installed]
            good = [name for name in names if name in installed]
            if failed:
                _probe(failed, state, target, plugins_dir, excludes_path, timeout, run)
            _warn_library_versions(good, plugins_dir, check, timeout)
            return False

        print(f"patchbay: installing plugins from {plugins_dir}", file=sys.stderr)
        deadline = time.monotonic() + timeout
        staging = Path(tempfile.mkdtemp(prefix=f".{target.name}.new.", dir=state))
        good = list(names)
        try:
            result: subprocess.CompletedProcess[str] | None = None
            try:
                result = run(names, staging, plugins_dir, excludes_path, timeout)
            except subprocess.TimeoutExpired:
                print("patchbay: plugin installation timed out; starting without "
                      "plugins", file=sys.stderr)
                _remove(target)
                _remove(stamp)
                return False
            except Exception as error:
                print(f"patchbay: plugin installation failed; starting without plugins: "
                      f"{error}", file=sys.stderr)
                _remove(target)
                _remove(stamp)
                return False
            if result.returncode != 0:
                print(_describe_failure("some plugins failed", result), file=sys.stderr)
                if len(names) == 1:
                    print("patchbay: plugin installation failed; starting without "
                          "plugins", file=sys.stderr)
                    _remove(target)
                    _remove(stamp)
                    return False
                good = _probe(names, state, target, plugins_dir, excludes_path,
                              max(0.0, deadline - time.monotonic()), run)
                if not good:
                    print("patchbay: no plugin installed; starting without plugins",
                          file=sys.stderr)
                    _remove(target)
                    _remove(stamp)
                    return False
                _remove(staging)
                staging = Path(tempfile.mkdtemp(prefix=f".{target.name}.new.", dir=state))
                remaining = max(0.0, deadline - time.monotonic())
                try:
                    result = run(good, staging, plugins_dir, excludes_path, remaining)
                except subprocess.TimeoutExpired:
                    print("patchbay: plugin installation timed out; starting without "
                          "plugins", file=sys.stderr)
                    _remove(target)
                    _remove(stamp)
                    return False
                except Exception as error:
                    print(f"patchbay: plugin installation failed; starting without "
                          f"plugins: {error}", file=sys.stderr)
                    _remove(target)
                    _remove(stamp)
                    return False
                if result.returncode != 0:
                    print(_describe_failure("installing the remaining plugins failed",
                                            result), file=sys.stderr)
                    print("patchbay: plugin installation failed; starting without "
                          "plugins", file=sys.stderr)
                    _remove(target)
                    _remove(stamp)
                    return False

            _remove(target)
            staging.rename(target)
            _stamp_write(stamp, fingerprint)
            print(f"patchbay: installed plugins from {plugins_dir}", file=sys.stderr)
            _warn_library_versions(good, plugins_dir, check, timeout)
            return True
        except OSError as error:
            print(f"patchbay: plugin installation failed; starting without plugins: "
                  f"{error}", file=sys.stderr)
            _remove(target)
            _remove(stamp)
            return False
        finally:
            _remove(staging)
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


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
            state = args.target.parent
            _remove(args.target)
            _remove(state / f"{args.target.name}.stamp")
        except Exception as cleanup_error:
            print(f"patchbay: could not clear old plugins: {cleanup_error}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
