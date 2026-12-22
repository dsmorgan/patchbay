"""The update check (#331, decision 8 of the install plan): once a day, the
poller reads the latest release from one public URL, and **Ops** says when it
is newer than the running version.

What leaves the machine: one unauthenticated GET of `URL`, with no query
string, no cookie, and these headers only: `User-Agent: patchbay` (no
version), `Accept`, and httpx's transport defaults (`Accept-Encoding`,
`Connection`). Nothing names the install. What comes back is one small JSON
document, of which patchbay keeps the tag.

Only the poller's own process asks on its own (`patchbay poll`, which the
poller runs for each cycle). The web process, including its Poll button, only
reads what was stored, with one exception: the **Check now** button on Ops asks
once, at most once a minute (`check_now`). A setting turns the check off: then
no request leaves, whoever asks.

A failed check raises no alert and fails no poll. It stores when it ran and
why it failed, and keeps the last release it found.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
from typing import Any, Callable

import httpx

from . import __version__, db, release, stack

URL = "https://api.github.com/repos/dsmorgan/patchbay/releases/latest"
HEADERS = {"User-Agent": "patchbay", "Accept": "application/vnd.github+json"}
STATE_KEY = "update_check"
EVERY_S = 86400.0           # a check, failed or not, waits this long for the next
MIN_NOW_S = 60.0            # **Check now** asks GitHub at most this often
TIMEOUT_S = 10.0
DEADLINE_S = 30.0           # for the whole answer: a slow drip can't hold the poller
MAX_BYTES = 256 * 1024      # of the answer, after any decompression
UPGRADE_LINE = "docker compose pull && docker compose up -d"
PINNED_STEPS = ("PATCHBAY_VERSION={v}", "PATCHBAY_ENGINES={v}")   # lines of the .env beside the stack file
PODMAN_GUIDE = "https://github.com/dsmorgan/patchbay/blob/main/docs/podman.md#upgrade"

_VERSION = re.compile(r"v?(\d{1,6})\.(\d{1,6})\.(\d{1,6})")


class BadAnswer(Exception):
    """An answer that isn't a usable release. The text is safe to show."""


def parse_version(text: Any) -> tuple[int, int, int] | None:
    """`0.40.0` or `v0.40.0` as numbers, so 0.40.0 sorts above 0.4.0. None for
    anything else, including a pre-release such as `0.41.0-rc1`."""
    m = _VERSION.fullmatch(text.strip()) if isinstance(text, str) else None
    return tuple(int(g) for g in m.groups()) if m else None   # type: ignore[return-value]


def release_tag(answer: Any) -> str:
    """The version, such as `0.41.0`, of a release in GitHub's answer."""
    if not isinstance(answer, dict):
        raise BadAnswer("the answer wasn't a release")
    if answer.get("draft") is True or answer.get("prerelease") is True:
        raise BadAnswer("the answer was a draft or a pre-release")
    tag = answer.get("tag_name")
    parsed = parse_version(tag)
    if parsed is None:
        raise BadAnswer("the release's version wasn't in the form 1.2.3")
    return ".".join(map(str, parsed))


def fetch() -> Any:
    """The one request. The answer's JSON; raises httpx.HTTPError, ValueError,
    or BadAnswer. Redirects aren't followed: the URL answers directly."""
    with httpx.Client(timeout=TIMEOUT_S, headers=HEADERS, follow_redirects=False) as client:
        with client.stream("GET", URL) as response:
            if response.status_code != 200:
                raise BadAnswer(f"GitHub answered {response.status_code}")
            body, until = b"", time.monotonic() + DEADLINE_S
            for chunk in response.iter_bytes():
                body += chunk
                if len(body) > MAX_BYTES:
                    raise BadAnswer("the answer was too large")
                if time.monotonic() > until:
                    raise BadAnswer("the answer came too slowly")
    return json.loads(body)


def state(conn: sqlite3.Connection) -> dict:
    """What the last checks stored: `checked` (when the schedule last ran a
    check, which `due` reads), `attempted` (when the latest request ran, a
    **Check now** that failed included; `checked` when none is stored), `latest`
    (the newest release found, or None), `error` (why the last one failed, or
    None). Empty when none ran or the row is unreadable."""
    try:
        raw = json.loads(db.get_state(conn, STATE_KEY) or "null")
    except ValueError:
        return {}
    if not isinstance(raw, dict):
        return {}
    checked, latest, error = raw.get("checked"), raw.get("latest"), raw.get("error")
    checked = checked if isinstance(checked, (int, float)) else None
    attempted = raw.get("attempted")
    return {"checked": checked,
            "attempted": attempted if isinstance(attempted, (int, float)) else checked,
            "latest": latest if isinstance(latest, str) and parse_version(latest) else None,
            "error": error if isinstance(error, str) else None}


def due(stored: dict, now: float) -> bool:
    checked = stored.get("checked")
    return checked is None or not (0 <= now - checked < EVERY_S)


def run(settings: Any, get: Callable[[], Any] | None = None) -> None:
    """The poller's step: ask if the setting is on, the settings were read,
    and a day has passed since the last check. Never raises."""
    if not settings.declarations_readable:
        return
    if not settings.update_check:
        _forget(settings)       # turned on again, the next poll checks
        return
    try:
        with db.connect(settings.db_path) as conn:
            stored = state(conn)
        now = db.now()
        if not due(stored, now):
            return
        if not _on_now(settings):       # turned off since this poll began
            return
        _ask_and_store(settings, stored, now, get)
    except Exception:       # a database that is busy or unreadable: try next poll
        return


def _ask_and_store(settings: Any, stored: dict, now: float,
                   get: Callable[[], Any] | None, manual: bool = False) -> dict | None:
    """Ask once, store what came back (a failure too), and return it. None
    when the setting was turned off while the request was out: then nothing
    is stored. A failed MANUAL ask is stored for display but leaves `checked`
    alone, so the poller's next check isn't pushed out by a day. Raises only
    for an unusable database."""
    latest, error = stored.get("latest"), None
    try:        # no connection is open while the request is
        latest = release_tag((get or fetch)())
    except BadAnswer as e:
        error = str(e)
    except httpx.TimeoutException:
        error = "GitHub didn't answer in time"
    except httpx.HTTPError:
        error = "patchbay couldn't reach GitHub"
    except ValueError:
        error = "the answer wasn't JSON"
    except Exception as e:      # whatever it is, it never fails the poll
        error = f"the check failed ({type(e).__name__})"
    if not _on_now(settings):       # ...or while the request was out
        return None
    keep = manual and error is not None
    result = {"checked": stored.get("checked") if keep else now, "attempted": now,
              "latest": latest, "error": error}
    with db.connect(settings.db_path) as conn:
        db.set_state(conn, STATE_KEY, json.dumps(result))
    return result


class Refused(Exception):
    """**Check now** can't run. The text is safe to show."""


_now_lock = threading.Lock()


def check_now(settings: Any, get: Callable[[], Any] | None = None) -> list[str]:
    """The Ops button: ask now, whatever the day's schedule says, and answer
    in report lines. One request at a time per process, and none within MIN_NOW_S of the
    last attempt (the stored one, the poller's too): a repeated click answers
    from what is stored. Raises Refused when the setting is off or unreadable,
    or another check is running."""
    if not settings.declarations_readable or not settings.update_check:
        raise Refused("the check for new releases is turned off on Settings")
    if not _now_lock.acquire(blocking=False):
        raise Refused("a check is already running")
    try:
        with db.connect(settings.db_path) as conn:
            stored = state(conn)
        now = db.now()
        checked = stored.get("attempted")
        if checked is not None and 0 <= now - checked < MIN_NOW_S:
            result, asked = stored, False
        else:
            result, asked = _ask_and_store(settings, stored, now, get, manual=True), True
            if result is None:
                raise Refused("the check was turned off while it ran")
    finally:
        _now_lock.release()
    lines = [] if asked else [f"[ok]   checked {max(0, round(now - checked))} s ago; "
                              "patchbay doesn't ask again within a minute"]
    if result.get("error"):
        lines.append(f"[warn] the check failed: {result['error']}")
    elif result.get("latest"):
        lines.append(f"[ok]   the latest release is {result['latest']}")
    return lines


def _on_now(settings: Any) -> bool:
    """The setting as it is now, not as the poll read it: someone may have
    turned the check off since. Unreadable settings count as off."""
    from .config import load_settings

    try:
        now = load_settings()
    except Exception:
        return False
    return bool(now.declarations_readable and now.update_check)


def _forget(settings: Any) -> None:
    """With the check off, Ops shows no past check, and turning it on again
    doesn't wait out the day since the last one."""
    try:
        with db.connect(settings.db_path) as conn:
            conn.execute("DELETE FROM app_state WHERE key = ?", (STATE_KEY,))
    except Exception:
        return


def major_guidance(running: str, latest: str) -> str | None:
    """What to do first when `latest` starts a later major than `running`, or
    None when a plain upgrade is allowed. ADR-0006: a move to the next major
    starts only from the last minor of the major you run; a major further out
    goes one major at a time. From 0.x, 1.0 takes any release."""
    a, b = parse_version(running), parse_version(latest)
    if not (a and b) or b[0] <= a[0]:
        return None
    if b[0] > a[0] + 1:
        return (f"Release {latest} is more than one major version ahead. Move up one major "
                f"at a time: first move to the last {a[0]}.x release, then to {a[0] + 1}.x.")
    if a[0] == 0:
        return None
    last = release.LAST_MINOR.get(a[0])
    if last is not None and a[1] == last:
        return None
    first = f"{a[0]}.{last}" if last is not None else f"the last {a[0]}.x release"
    return (f"Release {latest} starts a new major version, and patchbay moves to it only "
            f"from the last {a[0]}.x release. Install {first} first, start it once, "
            f"then upgrade to {latest}.")


def installs(latest: str, podman: bool) -> list[dict]:
    """The ways patchbay installs, each with the steps that upgrade it to
    LATEST: `key`, `title`, `note` (what to do first, or ""), `command`, and
    `open` and `tag` ("detected" for Podman, which the process can tell;
    "default" for Compose with pinned tags, which the docs recommend and
    nothing can tell from `latest`)."""
    pinned = "\n".join(line.format(v=latest or "X.Y.Z") for line in PINNED_STEPS)
    return [
        {"key": "pinned", "title": "Compose, image tags pinned",
         "note": "Set these two lines in the .env beside the stack file, then run:",
         "env": pinned, "command": UPGRADE_LINE, "open": not podman,
         "tag": "" if podman else "default"},
        {"key": "latest", "title": "Compose, image tag latest",
         "note": "Run this where patchbay's Compose file is:",
         "env": "", "command": UPGRADE_LINE, "open": False, "tag": ""},
        {"key": "podman", "title": "Podman, rootless bundle",
         "note": "Run these on the host, for a rootless install:",
         "env": "", "command": stack.upgrade_podman(latest), "open": podman, "tag": "detected" if podman else ""},
    ]


def view(conn: sqlite3.Connection, settings: Any, now: float | None = None,
         env: Any = None) -> dict:
    """What Ops shows: `running`, whether the check is `enabled`, and, from the
    stored check, `latest`, `newer` (a release above the running version),
    what to do about it (`guidance` when a newer major needs a step first,
    else `installs`, the steps for each way to install, with the detected one
    `open`; `podman` says which), `checked_ago` (minutes), and `error`. ENV is the process's
    environment (default: this process's)."""
    env = os.environ if env is None else env
    stored = state(conn) if settings.update_check else {}   # off: the version alone
    ran, latest = parse_version(__version__), parse_version(stored.get("latest"))
    checked = stored.get("attempted")
    now = db.now() if now is None else now
    podman = stack.under_podman(env)
    return {
        "running": __version__, "enabled": settings.update_check,
        "latest": stored.get("latest"),
        "newer": bool(ran and latest and latest > ran),
        "guidance": major_guidance(__version__, stored.get("latest") or ""),
        "podman": podman, "guide": PODMAN_GUIDE,
        "installs": installs(stored.get("latest") or "", podman),
        "checked_ago": None if checked is None else max(0, round((now - checked) / 60)),
        "error": stored.get("error"),
    }
