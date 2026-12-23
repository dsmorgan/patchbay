"""Install container plugins before the entrypoint starts patchbay.

Operators list collector plugins in ``plugins.requirements`` beside the
database. This module runs in the container entrypoint as uid 10001, before
the web UI or poller starts, and puts the installed packages in a target
directory that the entrypoint adds to ``PYTHONPATH``. Nothing here runs in an
ordinary checkout or for an install without that file.

The constraints file is baked into the image from the packages the image
shipped with, so a plugin cannot silently replace a library patchbay was
tested with. Installation is fail-open: a failed download or bad requirement
logs the error and keeps the previous plugin set, because a plugin must not
stop patchbay from starting.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Callable

STAMP_VERSION = "1"
REQUIREMENTS_NAME = "plugins.requirements"
PLUGINS_NAME = "plugins"
SITE_NAME = "site"
DEFAULT_CONSTRAINTS = "/app/patchbay-constraints.txt"
DEFAULT_UV = "uv"

Runner = Callable[..., subprocess.CompletedProcess[str]]


def _fingerprint(requirements: bytes, constraints: bytes) -> str:
    """The inputs that determine the installed plugin set."""
    h = hashlib.sha256()
    for part in (STAMP_VERSION.encode(), sys.version.encode(), constraints, requirements):
        h.update(len(part).to_bytes(8, "big"))
        h.update(part)
    return h.hexdigest()


def _has_requirements(data: bytes) -> bool:
    """Whether a requirements file names anything, ignoring comments and blank lines."""
    return any(line.strip() and not line.lstrip().startswith("#")
               for line in data.decode("utf-8", "replace").splitlines())


def _uv_env(root: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["UV_CACHE_DIR"] = str(root / "cache")
    # git and any build backend look in HOME; uid 10001 has no usable one in
    # the image, while the plugin directory is writable.
    env["HOME"] = str(root)
    return env


def _run_uv(requirements: Path, target: Path, constraints: Path,
            root: Path) -> subprocess.CompletedProcess[str]:
    uv = os.environ.get("PATCHBAY_UV", DEFAULT_UV)
    return subprocess.run(
        [uv, "pip", "install", "--python", sys.executable, "--target", str(target),
         "--constraints", str(constraints), "--no-progress", "-r", str(requirements)],
        capture_output=True, text=True, env=_uv_env(root), check=False)


def _remove(path: Path) -> None:
    try:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        elif path.exists() or path.is_symlink():
            path.unlink()
    except OSError:
        pass


def _cleanup_stale(root: Path) -> None:
    site, old = root / SITE_NAME, root / "site.old"
    if not site.exists() and old.exists():
        old.rename(site)
    for path in root.iterdir():
        if path.name.startswith(("site.new.", ".constraints.")) or path.name == "site.old":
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


def install(data_dir: Path, constraints_path: Path = Path(DEFAULT_CONSTRAINTS),
            run: Runner = _run_uv) -> bool:
    """Bring the plugin target in line with ``plugins.requirements``.

    Returns whether the installed set changed. A failed install logs its
    error and keeps the previous set; it does not raise for an operator's bad
    requirement or an unreachable network.
    """
    data_dir = Path(data_dir)
    requirements = data_dir / REQUIREMENTS_NAME
    root = data_dir / PLUGINS_NAME
    site = root / SITE_NAME
    stamp = root / ".stamp"
    if requirements.exists() and not requirements.is_file():
        print(f"patchbay: {requirements} is not a regular file; skipping plugin install",
              file=sys.stderr)
        return False
    if not requirements.is_file() and not root.exists():
        return False

    root.mkdir(parents=True, exist_ok=True)
    lock_path = root / ".lock"
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        _cleanup_stale(root)
        raw = requirements.read_bytes() if requirements.is_file() else b""
        if not _has_requirements(raw):
            if site.exists() or stamp.exists():
                _remove(site)
                _remove(stamp)
                print("patchbay: removed installed plugins; no requirements in "
                      f"{requirements}", file=sys.stderr)
                return True
            return False

        constraints_path = Path(constraints_path)
        constraints = constraints_path.read_bytes() if constraints_path.exists() else b""
        fingerprint = _fingerprint(raw, constraints)
        if site.is_dir() and _stamp_read(stamp) == fingerprint:
            return False

        target = Path(tempfile.mkdtemp(prefix="site.new.", dir=root))
        constraint_fd, constraints_name = tempfile.mkstemp(prefix=".constraints.", dir=root)
        os.close(constraint_fd)
        constraints_tmp = Path(constraints_name)
        constraints_tmp.chmod(0o600)
        try:
            constraints_tmp.write_bytes(constraints)
            print(f"patchbay: installing plugins from {requirements}", file=sys.stderr)
            result = run(requirements, target, constraints_tmp, root)
            if result.returncode != 0:
                output = "\n".join(part for part in (result.stdout, result.stderr) if part).strip()
                print("patchbay: plugin installation failed; keeping the previous "
                      f"plugins:\n{output}", file=sys.stderr)
                return False
            old = root / "site.old"
            _remove(old)
            if site.exists():
                site.rename(old)
            target.rename(site)
            _remove(old)
            _stamp_write(stamp, fingerprint)
            print(f"patchbay: installed plugins from {requirements}", file=sys.stderr)
            return True
        except OSError as e:
            print(f"patchbay: plugin installation failed; keeping the previous "
                  f"plugins: {e}", file=sys.stderr)
            return False
        finally:
            _remove(target)
            _remove(constraints_tmp)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", required=True, type=Path)
    parser.add_argument("--constraints", default=Path(DEFAULT_CONSTRAINTS), type=Path)
    args = parser.parse_args(argv)
    install(args.data_dir, args.constraints)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
