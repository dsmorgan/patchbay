"""The stack file (#337): `compose.yaml`, or `compose.app.yaml` without the
engines, which every release ships as an asset and nobody edits.

The file passes its revision to every patchbay service as `PATCHBAY_STACK`.
The revision changes only when the layout changes (ADR-0006, amendment of
#334), and a release supports every revision of its major (rule 3): an older
file lacks what a newer revision adds, and nothing else. **Ops** says when
the file is behind the revision this release ships, with the two commands that
refresh it.

`patchbay stack init` is the stack's one-time `init` service: it writes the
monitoring database's password into the volume that only the database and the
monitoring engine mount. When the volume has no password yet, it adopts
`MYSQL_PASSWORD` from `.env`: that's how an existing monitoring database keeps
its password after the volume is made again (#424).
"""

from __future__ import annotations

import os
import secrets
from typing import Mapping

from . import __version__

# The stack revision this release ships. scripts/stack_file.py writes it into
# compose.yaml and compose.app.yaml; raise it only with a layout change.
REVISION = 2

# The host port that the stack file publishes the web UI on: Compose's
# PATCHBAY_PORT default and the Quadlet unit's PublishPort. The app listens on
# 8080 inside its container, which is not where a browser goes (#524).
PUBLISHED_PORT = 8113

ASSETS = "https://github.com/dsmorgan/patchbay/releases/latest/download"
# What installs the newest file, run where it is (the quick start). Ops shows
# refresh() instead. compose.app.yaml is saved as compose.yaml, so every other
# command is the same for both files.
REFRESH = (f"curl -fsSLO {ASSETS}/compose.yaml", "docker compose up -d")
REFRESH_APP = (f"curl -fsSL -o compose.yaml {ASSETS}/compose.app.yaml", "docker compose up -d")


def refresh(app: bool = False) -> tuple[str, str]:
    """The commands that Ops shows: the file of the running release, which
    has the revision this release ships and its major's tag. The latest
    release's file could name the next major's images, and ADR-0006 allows a
    move to a major only from the last minor before it."""
    name = "compose.app.yaml" if app else "compose.yaml"
    url = f"https://github.com/dsmorgan/patchbay/releases/download/v{__version__}/{name}"
    get = f"curl -fsSL -o compose.yaml {url}" if app else f"curl -fsSLO {url}"
    return get, "docker compose up -d"

# The Podman unit bundle (#344) installs where a rootless user's Quadlet looks. Podman
# sets container=podman in every container it runs, so a container that sees it knows its
# stack came from the units, not from compose.yaml (#348).
UNITS_DIR = "~/.config/containers/systemd"
UNITS_DIR_ROOTFUL = "/etc/containers/systemd"


def under_podman(env: Mapping[str, str]) -> bool:
    return (env.get("container") or "").strip() == "podman"


def update_again(env: Mapping[str, str], adds: str = "") -> str:
    """What to do about an install whose stack file lacks what this release
    needs. `adds`: what the newer one brings."""
    if under_podman(env):
        return (f"Install the Podman units of this release again{adds} (see Upgrade in the "
                "Podman guide), then run `systemctl --user daemon-reload` and `systemctl --user "
                "restart patchbay` (for a rootful install, without --user).")
    return (f"Download the stack file of this release again{adds}, then run "
            "`docker compose up -d`.")


def refresh_podman() -> str:
    """The steps that refresh the Podman units to the running release's bundle,
    for a rootless install: the stack stops and the old units go first, because
    a later release can drop a unit (#344), which would otherwise keep running
    (#515). A rootful install uses sudo, /etc/containers/systemd,
    and no --user (the guide)."""
    url = (f"https://github.com/dsmorgan/patchbay/releases/download/v{__version__}"
           "/patchbay-quadlet.tar.gz")
    return _replace_units(url)


def upgrade_podman(version: str) -> str:
    """The upgrade steps of docs/podman.md for a rootless install, with
    VERSION set to the release to install."""
    url = "https://github.com/dsmorgan/patchbay/releases/download/v$VERSION/patchbay-quadlet.tar.gz"
    return f"VERSION={version}\n{_replace_units(url)}"


def _replace_units(url: str) -> str:
    """Download the bundle at URL and put it in place of the units, as one
    chain, so that a failed step stops the ones after it: nothing stops or
    goes unless the new archive is there and readable. The old download goes
    first, so it's never unpacked as the new one."""
    return " && \\\n".join((
        "rm -f patchbay-quadlet.tar.gz",
        f"curl -fsSLO {url}",
        "tar -tzf patchbay-quadlet.tar.gz > /dev/null",
        "systemctl --user stop patchbay",
        f"rm -f {UNITS_DIR}/patchbay*.container {UNITS_DIR}/patchbay*.volume {UNITS_DIR}/patchbay*.network",
        f"tar -xz -C {UNITS_DIR} -f patchbay-quadlet.tar.gz",
        "systemctl --user daemon-reload",
        "systemctl --user start patchbay"))


# Where the init service mounts the engine-secrets volume, and the file in it.
SECRETS_DIR = "/run/patchbay/engine"
DB_PASSWORD = "db-password"
ADOPT_VAR = "MYSQL_PASSWORD"


def revision(env: Mapping[str, str]) -> int | str | None:
    """The stack file's revision from PATCHBAY_STACK: a number, the text
    itself when it isn't one, or None without a stack file."""
    raw = (env.get("PATCHBAY_STACK") or "").strip()
    if not raw:
        return None
    return int(raw) if raw.isdigit() and len(raw) <= 6 else raw


def view(env: Mapping[str, str]) -> dict | None:
    """What Ops shows, or None for an install without the stack file (a
    checkout, the demo, or a compose file of the operator's own).
    `behind`: the file is an older revision than this release ships, so the
    `commands` refresh it. `newer`: the file is a later revision, as when
    PATCHBAY_VERSION names an earlier release than the file's. `unknown`: the
    value isn't a revision number."""
    found = revision(env)
    if found is None:
        return None
    number = found if isinstance(found, int) else None
    return {
        "revision": found, "ships": REVISION,
        "behind": number is not None and number < REVISION,
        "newer": number is not None and number > REVISION,
        "unknown": number is None,
        "commands": "\n".join(refresh()),
        "commands_app": "\n".join(refresh(app=True)),
        "podman": under_podman(env),
        "commands_podman": refresh_podman(),
    }


def stop_command(env: Mapping[str, str]) -> str:
    """The command that stops both patchbay services: the stack file names the
    poller `poller`; a compose file without PATCHBAY_STACK, such as one from
    before 0.36.0, `patchbay-poller`."""
    if revision(env) is not None:
        return "docker compose stop patchbay poller"
    return "docker compose stop patchbay patchbay-poller"


def run_earlier(env: Mapping[str, str], tag: str, first: str = "") -> str:
    """How to run an earlier image tag for one poll and come back, for the
    refusal of a database from before the floor (#441). `first`: a patchbay
    command to run on the earlier image before its services start. The steps
    depend on how this container was started, and the log line has to be enough
    by itself: a refused container restarts in a loop, so nothing can be run in
    it. The engines keep their version."""
    if under_podman(env):
        image = f"ghcr.io/dsmorgan/patchbay:{tag}"
        run = (f"`systemctl --user stop patchbay`, `podman run --rm -v patchbay-data:/data {image} "
               f"{first}`, " if first else "")
        return (f"To do that, set Image={image} in the patchbay, patchbay-poller, and "
                f"patchbay-init units, then run {run}`systemctl --user daemon-reload`, and "
                "`systemctl --user restart patchbay` (for a rootful install, with sudo and without "
                "--user). When Ops shows a finished poll, put the units back as they were, and "
                "reload and restart again.")
    if revision(env) is not None:
        run = (f"`{stop_command(env)}`, `docker compose run --rm patchbay {first}`, and "
               if first else "")
        return (f"To do that, set PATCHBAY_VERSION={tag} in the .env file beside compose.yaml, "
                f"then run {run}`docker compose up -d`. When Ops shows a finished poll, put the "
                ".env file back as it was and run `docker compose up -d` again.")
    run = (f"To do that, stop patchbay, run `{first}` with {tag}.x, and start {tag}.x. "
           if first else "")
    return (f"{run}In a container, that is the image tag {tag} for both the web service and the "
            "poller.")


def restore_here(env: Mapping[str, str], command: str, running: str) -> str:
    """How to run `command`, a `patchbay restore`, with release `running`, for
    the refusal of a database from a later one (#714). As in `run_earlier`, the
    log line has to be enough by itself: nothing runs in a container that
    restarts in a loop."""
    if under_podman(env):
        image = f"ghcr.io/dsmorgan/patchbay:{running}"
        return (f"`systemctl --user stop patchbay`, `podman run --rm -v patchbay-data:/data {image} "
                f"{command}`, then `systemctl --user start patchbay` (for a rootful install, run "
                "each with sudo, and systemctl without --user).")
    if revision(env) is not None:
        return (f"`{stop_command(env)}`, `docker compose run --rm patchbay {command}`, then "
                "`docker compose up -d`.")
    return (f"stop the web service and the poller, run `{command}` with this release, and start "
            "them again. With a compose file of your own, that's `docker compose stop patchbay "
            f"patchbay-poller`, `docker compose run --rm patchbay {command}`, then `docker compose "
            "up -d`.")


def init(directory: str, adopt: str | None) -> str:
    """Write the monitoring database's password into DIRECTORY once, and say
    what happened (never the password). A password already there stays: the
    database has it. Otherwise ADOPT, an existing install's MYSQL_PASSWORD,
    becomes the password, or a new random one does. Raises OSError."""
    path = os.path.join(directory, DB_PASSWORD)
    adopt = adopt if adopt and adopt.strip() else None
    try:
        with open(path, encoding="utf-8") as f:
            kept = f.read()
    except FileNotFoundError:
        kept = ""
    if kept.strip():
        if adopt is not None and adopt != kept:
            return ("kept the monitoring database's password. MYSQL_PASSWORD in .env "
                    "differs and is ignored, because the database already uses the "
                    "kept one. If the kept one is right, as after a rotation on Ops, "
                    "remove MYSQL_PASSWORD from .env. If this install started without "
                    "MYSQL_PASSWORD, so that init made the kept password, and your "
                    "database uses the one in .env, stop the stack, remove the "
                    "engine-secrets volume, and start again.")
        return "kept the monitoring database's password"
    # hex: the engine's startup scripts pass it through a shell unquoted
    password, said = (adopt, "adopted MYSQL_PASSWORD from .env as the monitoring "
                             "database's password") if adopt else (
        secrets.token_hex(16), "made a new password for the monitoring database. If this "
                               "install already has a monitoring database, set its password as "
                               "MYSQL_PASSWORD in .env, remove the engine-secrets volume, and "
                               "start again; or, when nobody knows its password, run the reset "
                               "that Ops shows, which sets it to the new one")
    tmp = f"{path}.tmp"
    try:
        os.unlink(tmp)          # a run that stopped part way
    except FileNotFoundError:
        pass
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(password)       # no newline: the engines read the whole file
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    return said
