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
those dependency requirements against the image's versions, whatever versions
the folder holds, and logs a warning naming the plugin and the library when one
needs another version.

Installation is fail-open: an unreadable wheel, a failed dependency, or a time
limit logs the error and starts patchbay without the plugins that didn't
install. Installed versions and ignored source archives are logged.

What didn't install, and why, also goes into a small JSON file in the plugin
folder, for Settings > Sources (:func:`skipped`). It lasts as long as the
folder, which each start replaces.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from collections.abc import Callable
from importlib import metadata
from pathlib import Path

DEFAULT_PLUGINS_DIR = Path("/plugins")
DEFAULT_TARGET = Path("/var/lib/patchbay/plugins")
DEFAULT_EXCLUDES = Path("/app/patchbay-excludes.txt")
DEFAULT_TIMEOUT = 120.0
DEFAULT_UV = "uv"
SOURCE_ARCHIVES = (".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz", ".txz", ".tar", ".zip")

RECORD = "patchbay-skipped.json"
RECORD_BYTES, RECORD_ENTRIES = 256 * 1024, 30
FILE_CHARS, WHY_CHARS = 200, 400
# name-version(-build)-python-abi-platform.whl: uv passes over any other name,
# such as the "x (1).whl" that a browser saves, and only says "not found"
WHEEL_NAME = re.compile(
    r"[\w.]+-[vV]?\d[\w.+!]*(?:-\d[\w.]*)?-[\w.]+-[\w.]+-[\w.]+\.whl")
BAD_NAME = ('The file name isn\'t a wheel file name, such as one with " (1)" added or ending in '
            '.WHL. Delete the file if it\'s a copy. If not, give it the name that it was built with.')
OTHER_MACHINE = ("Not for this machine or its Python version. You can ignore this if your "
                 "plugin loaded. If it didn't, build a wheel for this machine.")
UV_PROGRESS = re.compile(
    r"(Resolved|Prepared|Installed|Uninstalled|Audited|Downloaded|Built) \d+ packages? in ")
TIMED_OUT = "The time limit for installing plugins passed."

Runner = Callable[[list[str], Path, Path, Path, float], subprocess.CompletedProcess[str]]
Checker = Callable[[str, Path, dict[str, str], float], subprocess.CompletedProcess[str]]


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


def _clean(text: object, limit: int) -> str:
    """One short printable line without URLs, which can carry a password or token.
    File names and uv's messages come from whatever is in the folder."""
    line = "".join(c if c.isprintable() else " " for c in str(text)[:limit * 10])
    line = " ".join(re.sub(r"(?<![\w+.-])[A-Za-z][\w+.-]*://\S*", "(a URL)", line).split())
    return line if len(line) <= limit else line[:limit - 1].rstrip() + "\u2026"


def _entry(file: object, why: object) -> dict[str, str]:
    return {"file": _clean(file, FILE_CHARS), "why": _clean(why, WHY_CHARS)}


def _uv_reason(result: subprocess.CompletedProcess[str]) -> str:
    """uv's message without its interpreter line, hints, and drawing characters."""
    lines: list[str] = []
    for raw in _output(result).splitlines():
        line = re.sub(r"^[\s\u00d7\u2502\u251c\u2570\u2500\u25b6]*", "", raw)
        if line.startswith("hint:"):
            break
        prefix = re.match(r"(error|cause|Caused by):\s*", line)
        if prefix:
            line = line[prefix.end():]
            if lines and not lines[-1].endswith((".", ":")):
                lines[-1] += ":"
        if line and not line.startswith("Using ") and not UV_PROGRESS.match(line):
            lines.append(line)
    return " ".join(lines) or f"uv stopped with code {result.returncode}."


def _for_another_machine(project: str, reason: str) -> bool:
    """Whether uv says that no wheel of this project itself fits, not one that it needs.
    If another version fits and fails for what it needs, uv names both: keep its text."""
    if re.search(r"\bdepends? on\b", reason):
        return False
    return re.search(rf"(?<![\w-]){re.escape(project)}(==\S+)? (has|have) no wheels with a "
                     r"matching (platform|Python)", reason) is not None


def _write_record(target: Path, entries: list[dict[str, str]]) -> None:
    """Leave the list for the web UI, replacing anything a plugin put there.
    Failing to is logged and nothing more."""
    path = target / RECORD
    try:
        _remove(path)
        if not entries:
            return
        if len(entries) > RECORD_ENTRIES:
            more = len(entries) - RECORD_ENTRIES + 1
            entries = entries[:RECORD_ENTRIES - 1] + [
                _entry(f"{more} more", "The log lists them.")]
        target.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="ascii") as record:
            json.dump(entries, record)
    except Exception as error:
        print(f"patchbay: could not record the skipped plugins: {error}", file=sys.stderr)


def skipped(target: Path | None = None) -> list[dict[str, str]]:
    """What the last start didn't install, as {"file", "why"}. Empty without a
    record, or with one that can't be read."""
    path = (target or DEFAULT_TARGET) / RECORD
    try:
        if path.is_symlink() or not path.is_file():
            return []
        with path.open("rb") as record:
            data = record.read(RECORD_BYTES + 1)
        if len(data) > RECORD_BYTES:
            return []
        entries = json.loads(data)
    except (OSError, ValueError, RecursionError):
        return []
    if not isinstance(entries, list):
        return []
    return [_entry(e["file"], e["why"]) for e in entries[:RECORD_ENTRIES]
            if isinstance(e, dict) and isinstance(e.get("file"), str)
            and isinstance(e.get("why"), str)]


def _discover(plugins_dir: Path, skips: list[dict[str, str]]) -> dict[str, list[str]]:
    """Wheel files in the folder by project, sorted by normalized project name.

    Several wheels of one project (different versions or architectures) share
    the project name; uv picks the compatible wheel. Unreadable or invalid
    wheels and ignored source archives are logged; other non-wheel files are
    ignored without a message.
    """
    projects: dict[str, list[str]] = {}
    archives: list[str] = []
    usable = False
    for path in sorted(plugins_dir.iterdir(), key=lambda item: item.name):
        if path.suffix.lower() != ".whl":
            if path.name.lower().endswith(SOURCE_ARCHIVES):
                print(f"patchbay: ignoring source archive {path.name}; "
                      "build a wheel from it instead", file=sys.stderr)
                archives.append(path.name)
            continue
        try:
            projects.setdefault(_wheel_project(path), []).append(path.name)
        except Exception as error:  # a damaged file can raise nearly anything, such as zlib.error
            print(f"patchbay: skipping plugin wheel {path}: {error}", file=sys.stderr)
            skips.append(_entry(path.name, f"patchbay can't read this wheel: {error}"))
            continue
        if not WHEEL_NAME.fullmatch(path.name):
            print(f"patchbay: skipping plugin wheel {path}: {BAD_NAME}", file=sys.stderr)
            skips.append(_entry(path.name, BAD_NAME))
        else:
            usable = True
    # beside a wheel, an archive is what a build or a copied dist/ folder leaves
    if not usable:
        skips.extend(_entry(name, "A source archive. Build a wheel from it.")
                     for name in archives)
    return dict(sorted(projects.items()))


def _run_uv(projects: list[str], target: Path, plugins_dir: Path,
            excludes: Path, timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [DEFAULT_UV, "pip", "install", "--python", sys.executable, "--target", str(target),
         "--no-index", "--find-links", str(plugins_dir), "--offline", "--no-build",
         "--no-cache", "--no-progress", "--no-python-downloads",
         "--excludes", str(excludes), *projects],
        capture_output=True, text=True, check=False, timeout=timeout)


def _check_uv(project: str, plugins_dir: Path, image: dict[str, str],
              timeout: float) -> subprocess.CompletedProcess[str]:
    """Resolve one plugin against the image's installed libraries, without changes.
    The constraints keep uv from taking another version of one from the folder,
    which the real install never does (#803)."""
    with tempfile.NamedTemporaryFile("w", suffix=".txt", encoding="utf-8") as constraints:
        constraints.writelines(f"{name}=={version}\n" for name, version in image.items())
        constraints.flush()
        return subprocess.run(
            [DEFAULT_UV, "pip", "install", "--python", sys.executable, "--dry-run",
             "--no-index", "--find-links", str(plugins_dir), "--offline", "--no-build",
             "--no-cache", "--no-progress", "--no-python-downloads",
             "--constraints", constraints.name, project],
            capture_output=True, text=True, check=False, timeout=timeout)


def _image_versions(excludes: str) -> dict[str, str]:
    """The version of each library in the image that a plugin can't replace."""
    versions = {}
    for name in excludes.split():
        try:
            versions[_normalize(name)] = metadata.version(name)
        except metadata.PackageNotFoundError:
            continue
    return versions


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


def _warn_library_versions(projects: list[str], plugins_dir: Path, image: dict[str, str],
                           check: Checker, timeout: float) -> None:
    """Warn when a plugin needs a library at a different version than the image ships."""
    for project in sorted(projects):
        try:
            result = check(project, plugins_dir, image, timeout)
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
    skips: list[dict[str, str]] = []
    installed = _install(plugins_dir, target, excludes_path, timeout, run, check, skips)
    _write_record(target, skips)
    return installed


def _install(plugins_dir: Path, target: Path, excludes_path: Path, timeout: float,
             run: Runner, check: Checker, skips: list[dict[str, str]]) -> bool:
    if not plugins_dir.exists():
        print(f"patchbay: no plugin wheels in {plugins_dir}; starting without plugins",
              file=sys.stderr)
        return False
    if not plugins_dir.is_dir():
        print(f"patchbay: {plugins_dir} is not a folder; starting without plugins",
              file=sys.stderr)
        return False
    try:
        wheels = _discover(plugins_dir, skips)
    except OSError as error:
        print(f"patchbay: cannot read {plugins_dir}; starting without plugins: "
              f"{error}", file=sys.stderr)
        skips.append(_entry(plugins_dir, f"patchbay can't read this folder: {error}"))
        return False
    if not wheels:
        print(f"patchbay: no plugin wheels in {plugins_dir}; starting without plugins",
              file=sys.stderr)
        return False
    try:
        image = _image_versions(excludes_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as error:
        print(f"patchbay: cannot read {excludes_path}; starting without plugins: "
              f"{error}", file=sys.stderr)
        skips.append(_entry(plugins_dir, f"Nothing was installed. patchbay can't read "
                                         f"{excludes_path}: {error}"))
        return False

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        print(f"patchbay: cannot prepare {target.parent} for plugins; starting without "
              f"plugins: {error}", file=sys.stderr)
        skips.append(_entry(plugins_dir, f"Nothing was installed. patchbay can't write "
                                         f"{target.parent}: {error}"))
        return False

    print(f"patchbay: installing plugins from {plugins_dir}", file=sys.stderr)
    deadline = time.monotonic() + timeout
    for project in [name for name in wheels if name in image]:
        # uv would skip it, and call that a success
        print(f"patchbay: not installing {project} from {plugins_dir}: patchbay uses its "
              f"own version, {image[project]}", file=sys.stderr)
        del wheels[project]
    installed: list[str] = []
    failed: dict[str, str] = {}
    present: dict[str, str] = {}

    names = list(wheels)
    for index, project in enumerate(names):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            print("patchbay: plugin installation timed out; skipping the rest",
                  file=sys.stderr)
            failed.update(dict.fromkeys(names[index:], TIMED_OUT))
            break
        try:
            # naming the installed ones too makes uv refuse a conflicting library
            # instead of replacing it
            result = run([*installed, project], target, plugins_dir, excludes_path, remaining)
        except subprocess.TimeoutExpired:
            print(f"patchbay: plugin {project} timed out; skipping it", file=sys.stderr)
            failed.update(dict.fromkeys(names[index:], TIMED_OUT))
            break
        except Exception as error:
            print(f"patchbay: plugin {project} failed; skipping it: {error}",
                  file=sys.stderr)
            failed[project] = f"The install failed: {error}"
            continue
        if result.returncode == 0:
            installed.append(project)
            # a library can be there through the plugin that needs it. Read only after
            # a success: an install that broke off leaves a part of the plugin behind.
            present = _installed_versions(target)
        else:
            print(_describe_failure(f"skipping plugin {project}", result),
                  file=sys.stderr)
            reason = _uv_reason(result)
            failed[project] = (OTHER_MACHINE if _for_another_machine(project, reason)
                               else reason)

    for project, why in failed.items():
        # a project with only badly named files is listed already, with a better reason
        files = [name for name in wheels[project] if WHEEL_NAME.fullmatch(name)]
        if files and project not in present:
            skips.append(_entry(", ".join(files), why))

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
    _warn_library_versions(installed, plugins_dir, image, check, timeout)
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
        _write_record(args.target, [_entry(args.plugins_dir,
                                           f"Installing plugins failed: {error}")])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
