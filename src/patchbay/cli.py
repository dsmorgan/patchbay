"""patchbay CLI: run poll cycles and inspect the normalized model."""

from __future__ import annotations

import argparse
import contextlib
import logging
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from typing import Iterator

from . import (__version__, access, db, debug_proxy, device_view, dns_fallback, managed, pins, poll, premigrate,
               scheduled_backup, settings_store, stack, update_check, upgrade_report)
from .collectors import all_collectors, available
from . import sources
from .data_modes import tighten_at_start
from .config import (POLL_INTERVAL_DEFAULT, environment, load_settings, not_copied,
                     private_from, read_poll_interval, stored_settings, unusable_sources)
from .vault import KeyProblem, Vault, clean_up, key_file, locked_webhooks, protect_webhooks


# How long a poll waits for another one to finish (#109). A dead holder's
# lease lapses within db.POLL_LEASE_TTL; a live one renews it, so this caps
# the wait behind a poll that is genuinely running long.
POLL_LEASE_WAIT = 900.0
POLL_LEASE_RETRY = 2.0


# The signal `patchbay poller` sends its child on a stop (#109): a poll that
# is still waiting for the lease holds nothing, so it gives up and exits;
# one that holds the lease ignores it and finishes (a second stop aborts).
STOP_WAITING = getattr(signal, "SIGUSR1", None)   # None on Windows


@contextmanager
def _poll_lease(conn: sqlite3.Connection, path: str, owner: str) -> Iterator[str]:
    """Ready the database, then hold the cross-process poll lease for the
    with body. Yields "claimed", "timeout" (another poll kept it past
    POLL_LEASE_WAIT), or "stopped" (STOP_WAITING arrived while waiting).
    The web app's Poll button and this poller are separate processes, and
    two polls at once fail each other's collectors on SQLite's write lock.
    On exit the poll's work is committed (or, on an error, rolled back)
    before the lease goes back."""
    # `compose up` starts the web app and this poller together, and on a
    # fresh database both run the same schema migrations at once. Real
    # filesystems serialize that on SQLite's lock; Docker Desktop's
    # shared mounts (macOS/Windows) can surface the collision as a
    # spurious "disk I/O error" instead, so give the peer a moment and
    # try once more before believing it.
    try:
        db.init(conn)
    except sqlite3.OperationalError:
        time.sleep(3)
        db.init(conn)
    stopped = threading.Event()
    # signal handlers can only be set from the main thread (tests run polls
    # on others); elsewhere the wait just can't be interrupted
    handles_stop = (STOP_WAITING is not None
                    and threading.current_thread() is threading.main_thread())
    if handles_stop:
        signal.signal(STOP_WAITING, lambda signum, frame: stopped.set())
    try:
        poll.release_dead_lease(conn, path)
        deadline = time.monotonic() + POLL_LEASE_WAIT
        waiting = False
        while db.claim_poll_lease(conn, owner) != db.LEASE_CLAIMED:
            if time.monotonic() >= deadline:
                yield "timeout"
                return
            if not waiting:
                print("[wait] another poll is running; waiting for it",
                      file=sys.stderr, flush=True)
                waiting = True
            step_end = time.monotonic() + POLL_LEASE_RETRY
            while not stopped.is_set() and time.monotonic() < step_end:
                time.sleep(0.1)
            if stopped.is_set():
                yield "stopped"
                return
    finally:
        if handles_stop:   # leased (or leaving): a stop no longer ends this poll
            signal.signal(STOP_WAITING, signal.SIG_IGN)
    try:
        with db.lease_heartbeat(path, owner):
            yield "claimed"
    except BaseException:
        conn.rollback()
        raise
    else:
        conn.commit()
    finally:
        db.release_poll_lease(conn, owner)


def cmd_poll(args: argparse.Namespace) -> int:
    service = getattr(args, "service", settings_store.COMMAND)     # only the poller gives one
    refused = _hold_database("poll") or _prepare_database(
        "poll", create=service != settings_store.POLLER)
    if refused:
        return refused
    dns_fallback.install()      # reach the sources while DNS is down (#307)
    settings = load_settings()
    if settings.declarations_readable:
        # also when nothing is left to poll: what this environment had before
        # must not hold the other sources (#672). A busy database: next time
        with contextlib.suppress(sqlite3.Error), db.connect(settings.db_path) as conn:
            settings_store.note_env_sources(conn, environment(), service)
    collectors = available(settings)
    if args.source and settings.declarations_readable:
        missing = set(args.source) - set(collectors)
        if missing:
            unconfigured = set(args.source) & set(all_collectors())
            print(f"not configured or unknown: {', '.join(sorted(missing))} "
                  f"(configured: {', '.join(sorted(collectors)) or 'none'})", file=sys.stderr)
            return 2 if missing - unconfigured else 1
        collectors = {n: c for n, c in collectors.items() if n in args.source}
    if not collectors and settings.declarations_readable:
        print("no data sources — add one on the Settings page, or in the env file if "
              "sign-in is off", file=sys.stderr)
        return 1
    report = poll.Report(echo=poll.print_line)
    say = report.say
    owner = db.lease_owner("cli")
    with db.connect(settings.db_path) as conn, _poll_lease(conn, settings.db_path, owner) as leased:
        if leased == "stopped":
            print("[ok]   poll: stopped while waiting for another poll; nothing ran")
            return 0
        if leased == "timeout":
            print(f"[fail] poll: another poll held the lease for over "
                  f"{POLL_LEASE_WAIT:.0f}s; skipped this cycle", file=sys.stderr)
            return 1
        settings = poll.current_settings(conn, report, service)
        # a source added, changed, or removed during the wait
        collectors = {n: c for n, c in available(settings).items()
                      if not args.source or n in args.source}
        # one cycle, shared with the web app's Poll button (#206)
        cycle = poll.run_cycle(conn, settings, collectors, report,
                               configured=list(available(settings)),
                               full=not args.source, service=service,
                               limit=poll.SOURCE_LIMIT,      # not in the web app's process
                               asked=service != settings_store.POLLER)
        if not cycle.ran:
            return 1
        rc = 0 if cycle.ok else 1
        complete_start = cycle.started
        try:
            from . import snapshot as snap

            due = snap.due_today(conn, settings)
        except ImportError:  # no web extra installed — snapshots unavailable
            due = False
        except sqlite3.Error as e:   # busy: the next cycle checks again
            say(f"[warn] snapshot check: {e}", err=True)
            due = False
    # notifications leave after the poll transaction commits, so a slow or
    # unreachable receiver never holds the database
    poll.deliver(settings, cycle.notes, report)
    # after an upgrade, the first full poll adds the report (#327)
    upgrade_report.run(settings, cycle, full=not args.source)
    # the daily check for a newer release (#331): here, in the poller's own
    # process, and never in the web app. No connection is open while it asks.
    update_check.run(settings)
    # the daily backup (#341): its own connection, after the poll committed;
    # a failure is a line in the report and on Ops, never a failed poll
    for line in scheduled_backup.run(settings):
        say(line, err=line.startswith("[warn]"))
    # the daily snapshot runs after the poll transaction commits: it opens its
    # own connection and would otherwise contend with this one
    if due:
        failure = None
        try:
            path = snap.write_snapshot(settings)
            say(f"[ok]   snapshot: {path}")
        except snap.DeliveryError as e:
            say(f"[warn] snapshot written but delivery failed: {e}", err=True)
            failure = (e, "undelivered")
        except Exception as e:
            say(f"[fail] snapshot: {e}", err=True)
            failure = (e, "failed")
            rc = 1
        with db.connect(settings.db_path) as conn:
            if failure:
                # the snapshot-failed rule reads this on the next poll: this
                # cycle's alerting already ran, before the snapshot did
                db.record_snapshot_failure(conn, failure[0], kind=failure[1])
            snap.mark_done(conn)      # once a day even if delivery failed —
                                      # retrying every 5 min won't help
    # the cycle's whole report, dispatch and snapshot lines included (the
    # save above, inside the poll transaction, has the collection's only):
    # /ops shows it so a headless deployment's failures are visible
    try:
        with db.connect(settings.db_path) as conn:
            db.save_last_poll(conn, report.lines, complete_start)
    except sqlite3.Error as e:
        print(f"[warn] last poll record not saved: {e}", file=sys.stderr)
    return rc


WAIT_TRIES = 60       # 60 x 5 s: a cold LibreNMS needs a few minutes
WAIT_STEP = 5.0


def _wait_for(targets: list[str], stop: threading.Event) -> None:
    """Hold the first cycle until each HOST:PORT accepts a connection, then
    give up and carry on: the bound is the point. Waiting for the common case
    keeps the first poll from logging a failure that is always there, and
    never depending on it means a broken target cannot stall every other
    source. A stop request ends the wait at once."""
    for target in targets:
        host, _, port = target.rpartition(":")
        try:
            addr = (host, int(port))
        except ValueError:
            print(f"[wait]  {target!r} is not HOST:PORT — not waiting for it",
                  file=sys.stderr, flush=True)
            continue
        for i in range(WAIT_TRIES):
            if stop.is_set():
                return
            try:
                socket.create_connection(addr, 2).close()
            except OSError:
                stop.wait(WAIT_STEP)
                continue
            if i:
                print(f"[wait]  {target} up after {i * WAIT_STEP:.0f}s", flush=True)
            break
        else:
            print(f"[wait]  {target} still down after {WAIT_TRIES * WAIT_STEP:.0f}s"
                  " — polling without it", flush=True)


def _librenms_target(settings) -> str | None:
    """HOST:PORT of the LibreNMS source in the settings, or None without
    one (#329). The URL's own port, else the scheme's."""
    if not settings.librenms_url:
        return None
    from urllib.parse import urlsplit
    try:
        parts = urlsplit(settings.librenms_url if "//" in settings.librenms_url
                         else f"//{settings.librenms_url}")
        host = parts.hostname
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        return None
    return f"{host}:{port}" if host else None


def _prepare_database(what: str, *, create: bool = True) -> int | None:
    """ADR-0006 rule 4 and #325: before anything writes to the database,
    refuse a move between releases it doesn't support, and before a release
    migrates it, back it up (restoring it if the migration fails). Returns
    the exit status to stop with, or None to go on.

    Every command that would make a missing database of its own makes it
    here, under the lock and, on a stack's first run, in setup mode: a
    database that `show` made would start the web service with sign-in off.
    `access` and `settings import` refuse a missing database instead, and so
    does each poll that the poller runs (`create` off). After this, the process
    opens only a database that exists (db.set_started, #716).

    What this process read of the sign-in state before is forgotten: a peer
    may have made or migrated the database meanwhile, and the web service's
    start must judge setup mode from the database as it is now."""
    db.set_started(False)
    try:
        return premigrate.prepare(environment().get("PATCHBAY_DB", "patchbay.db"), what,
                                  create=create and what not in ("access", "settings import"))
    finally:
        db.set_started(True)
        access.forget()


def _hold_database(what: str) -> int | None:
    """Mark the database in use, so `patchbay restore` refuses (#328)."""
    return premigrate.hold(environment().get("PATCHBAY_DB", "patchbay.db"), what)


def _warn_not_copied() -> None:
    """Say once, as a service starts, which lines of the env file patchbay
    skips because they change how programs run (#664). Here and not in
    load_settings, which every poll runs in a process of its own. Names
    only, never values, and one with a line break or an escape code is
    printed as Python would write it."""
    env = environment()
    if names := not_copied(env):
        shown = ", ".join(n if n.isascii() and n.isprintable() else ascii(n) for n in names)
        print(f"[warn] patchbay doesn't use these lines in the env file ({env.get('PATCHBAY_ENV', '.env')}), "
              f"because they change how programs run or aren't valid names: {shown}. If you need one, "
              "set it in the environment that patchbay starts in", file=sys.stderr, flush=True)


def _managed_now(env) -> set[str]:
    """The sources whose engine patchbay runs and polls while the env file
    still owns the sources. From the link files, so not load_settings."""
    fields = sources.env_fields(env)
    typed = {n: sources.split_login(fields[s.address])[0]
             for n, s in sources.SOURCES.items() if fields[s.address]}
    return {m.source for m in managed.resolve(typed)[1] if m.state == "polled"}


def _start_settings(service: str = settings_store.COMMAND) -> None:
    """What both services do before they serve or poll: note which sources
    `service` has in its environment (#672), seed the settings on
    the first start (ADR-0005), make the key file, encrypt what an earlier
    release stored as text, and say once what no longer does anything or
    can't be read. Names only, never values. Never fatal: until the database
    is seeded, every reader works out the same settings, and the next poll
    tries again."""
    env = environment()
    held, locked, webhooks = None, {}, {}
    # first, so the database is already owner-only when it opens (#330).
    # Not load_settings, which would copy the env file into os.environ
    tighten_at_start(env)
    try:
        with db.connect(env.get("PATCHBAY_DB", "patchbay.db")) as conn:
            db.init(conn)
            settings_store.ensure(conn, env, service)
            stored = settings_store.read(conn)
            skipped, owned = stored.skipped, "sources" in stored.doc
            if not owned and sources.editable(env):
                held = settings_store.why_not_moved(conn, env, _managed_now(env))
            try:
                protect_webhooks(conn, env)
                clean_up(conn)
            except KeyProblem as e:
                if conn.execute("SELECT 1 FROM alert_transports").fetchone():
                    print(f"[warn] webhook URLs stay unencrypted for now. {e}",
                          file=sys.stderr, flush=True)
            except sqlite3.Error as e:
                print(f"[warn] an old copy of a webhook URL may still be in the database "
                      f"file, and the next start tries again to remove it: {e}",
                      file=sys.stderr, flush=True)
            # not load_settings: the poller's polls must see later edits of the env file
            locked, webhooks = unusable_sources(stored, env), locked_webhooks(conn, env)
    except settings_store.BadSettings as e:
        for line in e.errors:
            print(f"[warn] {settings_store.settings_file(env)}: {line}", file=sys.stderr)
        print(f"[warn] {settings_store.BLOCKED}",
              file=sys.stderr, flush=True)
        return
    except (sqlite3.Error, settings_store.DeclarationReadError) as e:
        print(f"[warn] settings: {e}", file=sys.stderr, flush=True)
        return
    for where, source in (("env file", f"the env file ({env.get('PATCHBAY_ENV', '.env')})"),
                          ("environment", "this service's environment, such as "
                                          "environment: in a compose file")):
        names = [var for var, at in settings_store.unused_lines(env) if at == where]
        if names:
            print(f"[warn] these lines in {source} no longer do anything, because "
                  f"you change them on the Settings page: {', '.join(names)}",
                  file=sys.stderr, flush=True)
        names = [var for var, at in settings_store.unused_lines(env, sources.VARS)
                 if at == where and owned]
        if names:
            print(f"[warn] patchbay keeps its data sources in the database now, so only "
                  f"`patchbay settings import` reads these lines in {source}: "
                  f"{', '.join(names)}", file=sys.stderr, flush=True)
    # the last poll before an upgrade used the stack's own engines, which
    # were never in an env file
    if held and not (held.managed_only and not sources.from_env(env)[0]):
        # the words of the box on Settings > Sources (#672)
        title = ("Your built-in sources are still in your env file"
                 if held.without or sources.from_env(env)[0]
                 else "You can't add a built-in source yet")
        print(f"[warn] {title}. {held}", file=sys.stderr, flush=True)
    if locked or webhooks:
        why = next(iter({**locked, **webhooks}.values()))
        names = [*(sources.title(n) for n in locked),
                 *(f"the webhook {n}" for n in webhooks)]
        print(f"[warn] patchbay can't read what it saved for {', '.join(names)}. {why} Put the "
              "right key file back, or enter each of them again: credentials on Settings, "
              "webhook URLs on Alerts", file=sys.stderr, flush=True)
    if skipped:
        print(f"[warn] {len(skipped)} malformed values were not imported; Settings lists them",
              file=sys.stderr, flush=True)


# How often the sleeping poller looks for a changed interval
INTERVAL_CHECK = 15.0


def _sleep_interval(stop: threading.Event, interval: float) -> float:
    """Sleep until the next poll is due, or `stop`. The interval is read
    again as it sleeps: /healthz uses a shorter one at once, and the old
    sleep could last a day. While the database can't be read, the last
    interval stands. Returns the interval it slept."""
    started, env = time.monotonic(), environment()
    while not stop.is_set():
        try:
            interval = read_poll_interval(env)
        except settings_store.DeclarationReadError:
            pass
        left = started + interval - time.monotonic()
        if left <= 0:
            break
        stop.wait(min(left, INTERVAL_CHECK))
    return interval


def cmd_poller(args: argparse.Namespace) -> int:
    """Poll forever: one `patchbay poll` per cycle, then sleep the poll
    interval. Stops promptly on SIGTERM or SIGINT (#111).

    This process is what a container runs as PID 1, where a signal with no
    handler is ignored: the old `sh -c 'while true; ...'` loop never saw
    `docker stop`, so every stop waited out the grace period and then
    SIGKILLed the poller, possibly mid-poll. A stop between polls ends the
    sleep and exits at once. A stop during a poll lets that poll finish,
    since a poll's work lands in transactions and its notifications leave
    after the last of them: aborting would lose one or the other. A second
    signal aborts the poll.

    Each cycle is its own process, so the env file is re-read every poll
    and a crashed poll cannot take the loop down, as before."""
    refused = _hold_database("poller") or _prepare_database("poller")
    if refused:
        return refused
    stop = threading.Event()
    child: subprocess.Popen | None = None
    seen = 0

    def on_signal(signum: int, frame) -> None:
        nonlocal seen
        seen += 1
        stop.set()
        busy = child is not None and child.poll() is None
        if seen == 1 and busy:
            print("[wait]  stopping after this poll (signal again to abort it)",
                  flush=True)
            # a child still waiting for another poll's lease holds nothing:
            # it gives up at once, or `docker stop` would sit out someone
            # else's poll. A child holding the lease ignores this (#109).
            if STOP_WAITING is not None:
                try:
                    child.send_signal(STOP_WAITING)
                except OSError:
                    pass
        elif seen > 1 and busy:
            print("[warn] aborting the poll", file=sys.stderr, flush=True)
            child.terminate()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    _warn_not_copied()
    _start_settings(settings_store.POLLER)
    targets = list(args.wait or [])
    try:
        lnms = _librenms_target(load_settings())
    except Exception as e:      # the wait is a courtesy: never block a poll on it
        print(f"[warn] poller: not waiting for LibreNMS: {e}", file=sys.stderr,
              flush=True)
        lnms = None
    if lnms and lnms.lower() not in (t.lower() for t in targets):
        targets.append(lnms)
    _wait_for(targets, stop)
    interval = POLL_INTERVAL_DEFAULT
    while not stop.is_set():
        try:
            child = subprocess.Popen(
                [sys.executable, "-m", "patchbay", "poll", "--service", settings_store.POLLER],
                start_new_session=True)  # a terminal's ^C is ours to handle
            if child.wait() == poll.OUT_OF_TIME:
                # the next poll leaves that source out: the others and alerting
                # have waited long enough (#718)
                print("[warn] poller: a source ran out of time and ended the poll; polling "
                      "again without it", file=sys.stderr, flush=True)
                continue
        except OSError as e:
            print(f"[fail] poller: could not start a poll: {e}", file=sys.stderr,
                  flush=True)
        interval = _sleep_interval(stop, interval)
    if seen > 1:
        print("[warn] poller: stopped, and the last poll was cut short",
              file=sys.stderr, flush=True)
        return 1   # the second signal cut a poll short
    print("[ok]   poller: stopped", flush=True)
    return 0


def cmd_healthcheck(args: argparse.Namespace) -> int:
    from . import healthcheck
    return healthcheck.run()


def cmd_mcp(args: argparse.Namespace) -> int:
    """The MCP tools over stdio: the client launches this, so stdout is the
    protocol and every message to a person goes to stderr."""
    try:
        from . import mcp_server
    except ImportError:
        print("patchbay mcp needs the web extra: pip install "
              "'patchbay[web] @ git+https://github.com/dsmorgan/patchbay'", file=sys.stderr)
        return 2
    mcp_server.run_stdio()
    return 0


def _announce_setup(settings, port: int) -> None:
    """The log lines of a new install (#335): the release and stack revision,
    and, until someone sets a password, where to go and the setup code. The
    code is made here, at each start, because the database keeps only its
    hash. It appears nowhere else."""
    in_stack = (environment().get("PATCHBAY_STACK") or "").strip()
    if in_stack:
        print(f"patchbay {__version__}, stack revision {in_stack}", flush=True)
    if not settings.setup:
        return
    try:
        with db.connect(settings.db_path) as conn:
            code = access.issue_code(conn)
    except sqlite3.Error as e:
        print(f"[warn] patchbay can't make a setup code ({e}); restart it to try again",
              file=sys.stderr, flush=True)
        return
    if code:
        scheme = "https" if settings.tls_mode == "direct" else "http"
        print("This install has no password yet.", flush=True)
        # in the stack the app listens on the container's port; a browser uses the published one
        shown = stack.PUBLISHED_PORT if in_stack else port
        print(f"Open {scheme}://<this host>:{shown}/setup and enter the setup code {code}",
              flush=True)
        podman = stack.under_podman(environment())
        if in_stack and podman:
            print("(That is the Podman unit's port. If you changed PublishPort=, use yours.)",
                  flush=True)
        elif in_stack:
            print("(That is the stack file's port. If you changed it, with PATCHBAY_PORT "
                  "in Compose or PublishPort= in the Podman unit, use yours.)", flush=True)
        print("Or set the password from the host: " + (
            "" if not in_stack else "podman exec -it patchbay " if podman
            else "docker compose exec patchbay ")
            + "patchbay access set-password", flush=True)


class _PublishedPort(logging.Filter):
    """In the stack, Uvicorn's "running on" line names the port inside the
    container, which no browser can open (#672). Say the one to open instead.
    Every other line passes as it is."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str) and record.msg.startswith("Uvicorn running on") \
                and isinstance(record.args, tuple) and len(record.args) == 3:
            _, _, port = record.args
            # the container can't see which port the host gives it
            record.msg = ("patchbay is ready on port %d, unless you changed it "
                          "(%d is only inside the container)")
            record.args = (stack.PUBLISHED_PORT, port)
            record.__dict__.pop("color_message", None)   # the terminal's copy of the old line
        return True


def _name_the_published_port() -> None:
    if stack.revision(environment()) is None:       # outside the stack, the port is the real one
        return
    logger = logging.getLogger("uvicorn.error")
    if not any(isinstance(f, _PublishedPort) for f in logger.filters):
        logger.addFilter(_PublishedPort())


def cmd_web(args: argparse.Namespace) -> int:
    import uvicorn

    refused = _hold_database("web") or _prepare_database("web")
    if refused:
        return refused
    from . import setup_restore
    setup_restore.sweep(environment().get("PATCHBAY_DB", "patchbay.db"),   # what a kill left (#360)
                        key_file(environment()))
    # Whether the database holds a password decides the sign-in mode (#335).
    # Wait for it here, as long as a migration's peer would, so that a busy
    # disk at the start neither opens an install that has a password nor
    # locks out one that runs with sign-in off.
    access.stored(environment().get("PATCHBAY_DB", "patchbay.db"), timeout=30)
    settings = load_settings()
    if settings.signin_unreadable and db.missing(settings.db_path):
        raise db.Missing(settings.db_path)      # main says it
    if settings.signin_unreadable:
        print("patchbay can't read the database to learn whether sign-in is on; "
              "nothing was changed. It starts once the database can be read.", file=sys.stderr)
        return 1
    if settings.auth_mode not in ("none", "password", "oidc"):
        print(f"PATCHBAY_AUTH={settings.auth_mode!r} — expected none, password, or oidc",
              file=sys.stderr)
        return 2
    if (settings.auth_mode == "password" and not settings.setup
            and not (settings.password_hash or settings.password_plain)):
        print("PATCHBAY_AUTH=password needs PATCHBAY_PASSWORD_HASH "
              "(from `patchbay hash-password`) or PATCHBAY_PASSWORD", file=sys.stderr)
        return 2
    if settings.auth_mode == "oidc":
        missing = [k for k, v in (("PATCHBAY_OIDC_CLIENT_ID", settings.oidc_client_id),
                                  ("PATCHBAY_OIDC_CLIENT_SECRET", settings.oidc_client_secret),
                                  ("PATCHBAY_OIDC_AUTH_URL", settings.oidc_auth_url),
                                  ("PATCHBAY_OIDC_TOKEN_URL", settings.oidc_token_url)) if not v]
        if missing:
            print(f"PATCHBAY_AUTH=oidc needs {', '.join(missing)}", file=sys.stderr)
            return 2
    # a misread host allowlist turns visitors away; say so where the
    # operator starting the server will see it, as well as on /ops
    for w in settings.parse_warnings:
        if w.startswith(("PATCHBAY_ALLOWED_HOSTS:", "PATCHBAY_SESSION_HOURS:")):
            print(f"[warn] {w}", file=sys.stderr)
    from .auth import OIDC_ANYONE_WARNING, OIDC_TLS_WARNING, oidc_anyone, oidc_tls_unverified
    if oidc_tls_unverified(settings):
        print(f"[warn] {OIDC_TLS_WARNING}", file=sys.stderr)
    if oidc_anyone(settings):
        print(f"[warn] {OIDC_ANYONE_WARNING}", file=sys.stderr)
    if (os.environ.get("PATCHBAY_EXPECT") or "").strip():   # removed in #199
        print("[warn] PATCHBAY_EXPECT is no longer supported and is ignored: "
              "silences replaced it in 0.24.0", file=sys.stderr)
    _announce_setup(settings, args.port)
    _warn_not_copied()
    _start_settings(settings_store.WEB)
    dns_fallback.install()      # the /graph proxy, /configs, and the Poll button (#307)
    _name_the_published_port()

    if settings.tls_mode == "off":
        uvicorn.run("patchbay.web:app", host=args.host, port=args.port)
        return 0
    if settings.tls_mode != "direct":
        print(f"PATCHBAY_TLS={settings.tls_mode!r} — expected off or direct", file=sys.stderr)
        return 2

    import threading
    import time
    from pathlib import Path

    cert, key = settings.tls_cert, settings.tls_key
    for var, p in (("PATCHBAY_TLS_CERT", cert), ("PATCHBAY_TLS_KEY", key)):
        if not p or not Path(p).is_file():
            print(f"PATCHBAY_TLS=direct needs {var} pointing at a readable PEM file",
                  file=sys.stderr)
            return 2

    def mtimes() -> list[int] | None:
        try:
            return [Path(cert).stat().st_mtime_ns, Path(key).stat().st_mtime_ns]
        except OSError:
            return None  # mid-replacement — try again next round

    # serve in a loop: when the cert/key files change on disk (an ACME client
    # renewed them), cycle the listener so the new cert takes effect without
    # anyone remembering to restart the service
    while True:
        server = uvicorn.Server(uvicorn.Config(
            "patchbay.web:app", host=args.host, port=args.port,
            ssl_certfile=cert, ssl_keyfile=key))
        renewed = threading.Event()
        baseline = mtimes()

        def watch():
            while not server.should_exit:
                time.sleep(60)
                current = mtimes()
                if current and current != baseline:
                    renewed.set()
                    server.should_exit = True
                    return

        threading.Thread(target=watch, daemon=True).start()
        server.run()
        if not renewed.is_set():  # real shutdown (signal), not a renewal
            return 0
        print("[tls] certificate changed on disk — restarting listener")


def cmd_snapshot(args: argparse.Namespace) -> int:
    refused = _prepare_database("snapshot")
    if refused:
        return refused
    settings = load_settings()
    try:
        # snapshot imports the pages only when it renders one, so ask for them here
        from . import config_view, web  # noqa: F401
        from .snapshot import DeliveryError, write_snapshot
    except ImportError as e:
        print(f"snapshot needs the web extra "
              f"(pip install 'patchbay[web] @ git+https://github.com/dsmorgan/patchbay'): {e}",
              file=sys.stderr)
        return 2

    try:
        path = write_snapshot(settings, args.out)
    except DeliveryError as e:
        print(f"snapshot written locally, delivery failed: {e}", file=sys.stderr)
        return 1
    print(f"{path} ({path.stat().st_size / 1e6:.1f} MB)"
          + (f" -> {settings.snapshot_deliver_dir}"
             if settings.snapshot_deliver_dir and not args.out else ""))
    return 0


def cmd_demo(args: argparse.Namespace) -> int:
    import os

    from . import demo

    path = args.db
    if os.path.exists(path):
        import sqlite3

        try:
            with db.connect(path) as conn:
                is_demo = db.get_state(conn, demo.MARKER) == "1"
        except sqlite3.Error:
            is_demo = False   # not even a patchbay database — definitely guard
        # never silently overwrite a database that a real poll built
        if not (is_demo or args.force):
            print(f"{path} exists and is not a demo database — use --force to "
                  f"overwrite, or --db for another path", file=sys.stderr)
            return 2
        os.remove(path)
    with db.connect(path) as conn:
        summary = demo.seed(conn)
    print(f"demo network written to {path} ({summary})")
    print(f"view it:      PATCHBAY_DB={path} patchbay web")
    print(f"snapshot it:  PATCHBAY_DB={path} patchbay snapshot")
    return 0


def cmd_hash_password(args: argparse.Namespace) -> int:
    import getpass

    from .auth import hash_password

    pw = getpass.getpass("password: ")
    if pw != getpass.getpass("again: "):
        print("mismatch — nothing hashed", file=sys.stderr)
        return 1
    print(f"PATCHBAY_PASSWORD_HASH={hash_password(pw)}")
    return 0


def cmd_access_set_password(args: argparse.Namespace) -> int:
    """Set or replace the sign-in password (#335): the first one on a new
    install, and the way back in after a forgotten one. It ends every
    session, because the sessions are bound to the password's hash."""
    import getpass

    from .auth import hash_password

    env = environment()
    locked = access.env_lock(env)
    if locked:
        print(f"{locked} is set in the environment or the env file, so the env file owns the "
              f"password and patchbay can't change it here. Change {locked} there, "
              "or remove it to manage the password with this command.", file=sys.stderr)
        return 1
    path = env.get("PATCHBAY_DB", "patchbay.db")
    if not os.path.exists(path):
        print(f"There is no database at {path}. Start patchbay once, then run this again.",
              file=sys.stderr)
        return 1
    if args.stdin:
        password = sys.stdin.readline().rstrip("\r\n")
    else:
        password = getpass.getpass("new password: ")
        if password != getpass.getpass("again: "):
            print("The two passwords differ. Nothing changed.", file=sys.stderr)
            return 1
    problem = access.password_problem(password)
    if problem:
        print(f"{problem} Nothing changed.", file=sys.stderr)
        return 1
    refused = _prepare_database("access")
    if refused:
        return refused
    try:
        # the migration lock, so a setup restore can't swap its backup in between
        # (and over) this write; a restore holds it for seconds
        with premigrate._locked(os.path.dirname(os.path.abspath(path)), "access", 15.0,
                                ceiling=15.0), db.connect(path) as conn:
            conn.execute("PRAGMA busy_timeout = 30000")
            db.init(conn)
            access.set_password(conn, settings_store.COMMAND_LINE, hash_password(password))
    except premigrate.LockTimeout as e:
        print(f"{e}. A restore or a start may be running. Nothing changed; try again in a "
              "minute.", file=sys.stderr)
        return 1
    except sqlite3.Error as e:
        print(f"patchbay couldn't write the password: {e}. Nothing changed.", file=sys.stderr)
        return 1
    print("The password is set, and sign-in is on. Everyone who was signed in must sign in again.")
    return 0


def _inside(path: str, directory: str) -> bool:
    """Whether path, with symlinks resolved, sits at or under directory."""
    path, directory = os.path.realpath(path), os.path.realpath(directory)
    return os.path.commonpath([path, directory]) == directory


def cmd_backup(args: argparse.Namespace) -> int:
    settings = load_settings()
    dest = args.path
    if os.path.isdir(dest) or dest.endswith(("/", os.sep)):  # a separator means a directory
        dest = os.path.join(dest, time.strftime("patchbay-%Y%m%d-%H%M%S.db"))
    # the copy holds webhook tokens and the redaction key; the delivery
    # share is off-host and meant to be readable by a sync client
    for deliver in private_from(settings):
        if not _inside(dest, deliver):
            continue
        where = ("PATCHBAY_SNAPSHOT_DELIVER_DIR"
                 if deliver == settings.snapshot_deliver_dir
                 and settings.snapshot_deliver_from == "env" else "the share")
        print(f"refusing to write {dest}: it is inside {where}, "
              f"and the database holds secrets. Choose a private directory.",
              file=sys.stderr)
        return 2
    if os.path.exists(dest) and not args.force:
        print(f"{dest} exists — use --force to overwrite it", file=sys.stderr)
        return 2
    try:
        size = db.backup(settings.db_path, dest, force=args.force)
    except (OSError, sqlite3.Error) as e:
        print(f"backup failed: {e}", file=sys.stderr)
        return 1
    print(f"backup written: {dest} ({size:,} bytes, mode 600; contains secrets)")
    print(f"the key file isn't in it: keep a copy of {key_file(environment())} "
          "somewhere else", file=sys.stderr)
    return 0


def cmd_restore(args: argparse.Namespace) -> int:
    # Never `_prepare_database`: this runs on a database that the release
    # refuses to start on (#324), and it must not back up or migrate it.
    return premigrate.run_restore(environment().get("PATCHBAY_DB", "patchbay.db"),
                                  args.file, args.pre_upgrade, args.with_backup_signin)


def cmd_settings_export(args: argparse.Namespace) -> int:
    env = environment()
    db_path = env.get("PATCHBAY_DB", "patchbay.db")
    if not os.path.exists(db_path):     # a wrong path is not an empty site
        print(f"no database at {db_path}", file=sys.stderr)
        return 1
    try:
        stored = stored_settings(db_path)
        if not stored.seeded:
            settings_store.site_file(env)   # don't export around a bad file
        text = settings_store.to_toml(settings_store.effective(stored, env)[0])
        if not args.path:
            sys.stdout.write(text)
            return 0
        with open(args.path, "w" if args.force else "x", encoding="utf-8") as f:
            f.write(text)
    except settings_store.DeclarationReadError as e:
        print(f"could not read the settings: {e}", file=sys.stderr)
    except settings_store.BadSettings as e:
        print("\n".join(f"{settings_store.settings_file(env)}: {line}" for line in e.errors),
              file=sys.stderr)
    except FileExistsError:
        print(f"{args.path} exists — use --force to overwrite it", file=sys.stderr)
    except OSError as e:
        print(f"export failed: {e}", file=sys.stderr)
    else:
        print(f"settings written: {args.path}")
        return 0
    return 1


def cmd_settings_import(args: argparse.Namespace) -> int:
    """Make the database's settings what the file says, removals included.
    The credentials of the sources in it come from the environment, and only
    of those in it: anyone who may edit sources can change the address of one
    that the file doesn't settle. So does the password of each login in it,
    from the variable that its `password_env` names (#356), and its enable
    password, from `enable_env` (#426), and so does each secret of a plugin,
    from the variable that `secret_env` names for it (#644)."""
    if args.dry_run:    # reads only: no backup, no migration
        refused = premigrate.refusal(
            environment().get("PATCHBAY_DB", "patchbay.db"), "settings import")
    else:
        refused = _prepare_database("settings import")
    if refused:
        return refused
    env = environment()
    owned = ignored = False
    held = None
    had = True              # the database owned the sources before this import
    moved: set[str] = set()     # ... or else the ones that move now
    from_file = None            # the first start's settings file, if they come from it
    # the logins' passwords (#356), each from the variable its entry names,
    # with their enable passwords (#426)
    passwords: dict[str, str | settings_store.Typed] = {}
    login_notes: list[str] = []     # and the plugins'

    def apply(old: dict, saved: dict, vault: Vault, conn: sqlite3.Connection) -> tuple[dict, dict]:
        nonlocal owned, ignored
        new = settings_store.with_file(old, doc)
        owned = "sources" in old
        moved.clear()
        if owned and not had:
            moved.update(e["source"] for e in old["sources"])
        ignored = "sources" in doc and not owned
        login_notes.clear()
        if "logins" in doc:
            found, problems = settings_store.login_secrets_from_env(env, doc["logins"])
            login_notes.extend(problems)
            passwords.clear()
            # compared with the key file itself, also in a dry run, whose
            # scratch vault can't open what is saved (reading changes nothing)
            passwords.update(settings_store.new_login_secrets(
                Vault(env), settings_store.read(conn).login_secrets, new, found, login_notes))
        found = (sources.credentials_for(env, new["sources"])
                 if owned and "sources" in doc else {})
        if "plugins" in doc:        # each secret from the variable that its entry names (#644)
            plugin_secrets, problems = settings_store.plugin_secrets_from_env(env, new["plugins"])
            found |= plugin_secrets
            login_notes.extend(problems + settings_store.plugin_notes(new["plugins"]))
        return new, settings_store.new_credentials(
            vault, saved, settings_store.source_entries(old),
            settings_store.source_entries(new), found)

    def snmp_secrets(old: dict, new: dict, stored) -> dict:
        """The SNMP credentials' secrets from the environment, through the
        variables that the file names (#354), where they differ from the
        saved ones."""
        return settings_store.new_snmp_secrets(Vault(env), stored, settings_store.snmp_from_env(
            env, doc.get("snmp_credentials", [])))

    def new_key() -> None:
        """--new-key, also for an import that saves no secret: the lost key
        can be all that keeps the sources in the env file."""
        vault = Vault(env)
        if vault.exists():
            print(f"the key file {vault.path} exists, so --new-key does nothing", file=sys.stderr)
        elif args.dry_run:
            vault.check(creatable=True)
            print(f"would make a new key file, {vault.path}", file=sys.stderr)
        else:
            vault.create()
            print(f"made a new key file, {vault.path}. Enter again what the old one encrypted",
                  file=sys.stderr)

    path = args.path or settings_store.settings_file(env)
    db_path = env.get("PATCHBAY_DB", "patchbay.db")
    if not os.path.exists(db_path):     # the first start reads the file by itself
        print(f"no database at {db_path}\nnothing imported", file=sys.stderr)
        return 1
    try:
        doc = settings_store.read_file(path)
        path = settings_store.settings_file(env)    # what the first start reads
        if args.new_key:
            new_key()
        if args.dry_run:        # reads only, even before the first start
            with contextlib.closing(sqlite3.connect(db_path, timeout=30)) as conn:
                conn.row_factory = sqlite3.Row
                if not settings_store.read(conn).seeded:
                    settings_store.site_file(env)
                had = "sources" in settings_store.read(conn).doc
                from_file = settings_store.file_with_sources(conn, env)
                old, saved, vault = settings_store.preview(conn, env)
                new, entered = apply(old, saved, vault, conn)
                changes = settings_store.diff(old, new)
                changes += [line for name, typed in passwords.items()
                            for line in settings_store.typed_lines(name, typed)]
                merged = settings_store.merge_credentials(
                    vault, saved, settings_store.source_entries(old),
                    settings_store.source_entries(new), entered)[0]
                changes += settings_store.credential_changes(
                    merged, settings_store.source_entries(new))
                found = snmp_secrets(old, new, settings_store.read(conn))
                changes += [settings_store.Change(
                    settings_store.SNMP_SECRET, "credential", (n,), None,
                    {"name": n, "what": "saved"}) for n in found]
                if passwords or found or any(merged.values()):
                    settings_store.check_new_key(conn, env, False, args.new_key)
                if ignored and sources.editable(env):
                    held = settings_store.why_not_moved(conn, env)
        else:
            with db.connect(db_path) as conn:
                conn.execute("PRAGMA busy_timeout = 30000")   # a poll may be writing
                db.init(conn)
                had = "sources" in settings_store.read(conn).doc
                from_file = settings_store.file_with_sources(conn, env)
                changes = settings_store.change_sources(
                    conn, env, settings_store.COMMAND_LINE,
                    lambda old, saved: apply(old, saved, Vault(env), conn),
                    settles=settings_store.SETTINGS, logins=passwords, devices=True,
                    snmp=snmp_secrets, new_key=args.new_key)
                if ignored and sources.editable(env):
                    held = settings_store.why_not_moved(conn, env)
    except settings_store.BadSettings as e:
        print("\n".join(f"{path}: {line}" for line in e.errors) + "\nnothing imported",
              file=sys.stderr)
        return 1
    except (sqlite3.Error, settings_store.DeclarationReadError) as e:
        print(f"could not read or write the settings: {e}\nnothing imported", file=sys.stderr)
        return 1
    except settings_store.NeedsCredential as e:
        if e.source not in sources.SOURCES:
            print(f"{path}: a setting or the certificate check of the plugin {e.source} changes, or "
                  "its saved credential can't be read, so patchbay needs its secrets again. Name an "
                  "environment variable for each one under secret_env, and set it"
                  "\nnothing imported", file=sys.stderr)
            return 1
        s = sources.SOURCES[e.source]
        names = [v for f in (s.parts.values() or [s.address]) for v in s.vars[f][:1]]
        print(f"{path}: the address or the certificate check of {s.title} changes, or its saved "
              f"credential can't be read, so set {' and '.join(names)} in the environment. If "
              f"{s.vars[s.address][0]} is set too, it must be the file's address"
              + ("" if s.parts else ", with the user name and password in it")
              + "\nnothing imported", file=sys.stderr)
        return 1
    except KeyProblem as e:
        print(f"could not encrypt a credential. {e}\nnothing imported", file=sys.stderr)
        return 1
    except settings_store.DevicesRefused as e:
        print(f"{path}: {e}\nnothing imported", file=sys.stderr)
        return 1
    if held:
        print(f"the sources in the file were not imported, because they are still in the env "
              f"file. {held}", file=sys.stderr)
    elif ignored:
        print("the sources in the file were not imported: they stay in the env file while "
              f"sign-in is off and {sources.OVERRIDE} isn't on", file=sys.stderr)
    listed = {e["source"] for e in doc.get("sources", [])}
    unread = sorted({var for var, name in sources.VARS.items()
                     if env.get(var) and name not in listed}) if owned else []
    # a source that moved in this import was read, whatever the file lists
    carried = [var for var in unread if sources.VARS[var] in moved]
    unread = [var for var in unread if var not in carried]
    if carried:
        names = {sources.VARS[var] for var in carried}
        if "sources" not in doc:
            what = "and the file, which has no sources, changes none of them"
        else:
            did = "would then remove" if args.dry_run else "then removed"
            what = f"and the file {did} these sources, because it doesn't list them"
        move = "would move" if args.dry_run else "moved"
        where = (f"from the env file into the database: {', '.join(carried)}" if not from_file else
                 f"into the database from {from_file}, the settings file of the first start: "
                 f"{sources.titles(names)}")
        print(f"{move} {where}, {what}", file=sys.stderr)
    if unread:
        print(f"not imported, because the file doesn't list the source: {', '.join(unread)}",
              file=sys.stderr)
    for line in login_notes:
        print(line, file=sys.stderr)
    for c in changes:
        print(c)
    gone = [c.old["name"] for c in changes if c.setting == "devices" and c.kind == "remove"]
    if gone:
        print(f"deleted from patchbay's list, but not from the monitoring engine: "
              f"{', '.join(gone)}. The engine keeps them, with their history.",
              file=sys.stderr)
    # a device without an SNMP credential is for the config backup engine alone
    added = [c.new["name"] for c in changes
             if c.setting == "devices" and c.kind == "add" and "snmp" in c.new]
    if added:
        print(f"the next poll adds these to the monitoring engine, if the stack runs it: "
              f"{', '.join(added)}", file=sys.stderr)
    n = f"{len(changes)} {'change' if len(changes) == 1 else 'changes'}"
    print((f"{n} to import; nothing written" if args.dry_run else
           f"{n} imported; the next poll uses them") if changes
          else "the settings already match the file", file=sys.stderr)
    return 1 if held else 0


def cmd_show(args: argparse.Namespace) -> int:
    refused = _prepare_database("show")
    if refused:
        return refused
    settings = load_settings()
    queries = {
        "devices": "SELECT name, mgmt_ip, os, status, source, role, last_seen "
                   "FROM devices ORDER BY name",
        "links": "SELECT a_device, a_interface, b_device, b_interface, source FROM links "
                 "ORDER BY a_device, a_interface",
        "subnets": "SELECT cidr, description, vlan, source FROM subnets ORDER BY cidr",
        "vlans": "SELECT vid, name, source FROM vlans ORDER BY vid",
        "endpoints": "SELECT mac, ip, hostname, device, interface FROM endpoints ORDER BY hostname",
    }
    with db.connect(settings.db_path) as conn:
        db.init(conn)
        rows = conn.execute(queries[args.table]).fetchall()
        if args.table == "devices":
            rows = [(d["name"], d["mgmt_ip"], d["os"], d["status"], d["source"])
                    for d in device_view.as_shown(conn, rows)]
    for row in rows:
        print("  ".join("-" if v is None else str(v) for v in row))
    print(f"({len(rows)} {args.table})", file=sys.stderr)
    return 0


def cmd_pin_ips(args: argparse.Namespace) -> int:
    """Plan or apply LibreNMS IP overrides from DNS, once (#304, #307, #309):
    the same address choice and ownership rules as Sync all on Ops, from
    LibreNMS read live."""
    refused = _prepare_database("pin-ips")
    if refused:
        return refused
    from . import pin_ips

    dns_fallback.install()      # it reads LibreNMS, also during an outage
    settings = load_settings()
    try:
        devices = pin_ips.librenms_devices(settings)
    except pin_ips.Unavailable as e:
        print(f"{e}. Nothing checked.", file=sys.stderr)
        return 2
    chosen = devices
    if args.device:
        chosen, problems = pin_ips.select(devices, args.device)
        if problems:
            print("\n".join(problems) + ". Nothing checked.", file=sys.stderr)
            return 2
    with db.connect(settings.db_path) as conn:
        db.init(conn)
        rows, todo = pin_ips.sync_plan(conn, settings, chosen)
        print(pin_ips.table(rows))
        print(pin_ips.summary(rows), file=sys.stderr)
        if not args.apply:
            return 0
        if settings.librenms_pin_ips not in pins.WRITING:
            print("Pin LibreNMS devices to their DNS addresses is off on Settings, "
                  "so patchbay writes nothing to LibreNMS. Nothing written.", file=sys.stderr)
            return 2
        # the poll lease, as a Sync on Ops takes it: the poll's pin step
        # never runs beside this
        owner = db.lease_owner("cli")
        if db.claim_poll_lease(conn, owner) != db.LEASE_CLAIMED:
            print("A poll is running: try again after it. Nothing written.", file=sys.stderr)
            return 2
        try:
            with db.lease_heartbeat(settings.db_path, owner):
                results = pin_ips.sync(conn, settings, rows, todo)
        except pin_ips.Unavailable as e:
            print(f"{e}. Nothing written.", file=sys.stderr)
            return 2
        finally:
            db.release_poll_lease(conn, owner)
    for r in results:
        if r.skipped:
            print(f"[skip] {r.row.hostname}: marked Don't pin")
        elif r.ok:
            print(f"[ok]   {r.row.hostname}: overwrite_ip set to {r.row.target}")
        else:
            print(f"[fail] {r.row.hostname}: {r.why}")
    wrote = sum(r.ok for r in results)
    failed = sum(not r.ok and not r.skipped for r in results)
    print(f"{wrote} set, {failed} failed, {len(rows) - len(todo)} left as they are",
          file=sys.stderr)
    return 1 if failed else 0


def cmd_stack_init(args: argparse.Namespace) -> int:
    """The stack file's one-time `init` service (#337): the monitoring
    database's password, written once into the engine-secrets volume. Reads
    no settings and opens no database."""
    try:
        said = stack.init(stack.SECRETS_DIR, os.environ.get(stack.ADOPT_VAR))
    except OSError as e:
        print(f"patchbay stack init: can't write {stack.SECRETS_DIR}/{stack.DB_PASSWORD} "
              f"as uid {os.getuid()}: {e.strerror or e}. The engine-secrets volume must "
              f"be writable by the image's user; remove the volume and start again if "
              f"something else created it.", file=sys.stderr)
        return 1
    print(f"patchbay stack init: {said}", flush=True)
    return 0


def cmd_stack_proxy(args: argparse.Namespace) -> int:
    """The stack file's `debug-proxy` service (#339): a forwarder to the two
    engines' UIs. Reads no settings and opens no database."""
    return debug_proxy.run()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="patchbay", description="homelab network console")
    parser.add_argument("--version", action="version", version=f"patchbay {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_poll = sub.add_parser("poll", help="run collectors")
    p_poll.add_argument("--source", action="append", help="only this collector (repeatable)")
    # which service's environment this poll has: the poller names itself, and
    # anyone else's poll is a command's (settings_store.note_env_sources)
    p_poll.add_argument("--service", default=settings_store.COMMAND, help=argparse.SUPPRESS,
                        choices=(settings_store.POLLER, settings_store.COMMAND))
    p_poll.set_defaults(func=cmd_poll)

    p_poller = sub.add_parser(
        "poller", help="poll on a loop, stopping "
        "promptly on SIGTERM; what the compose files run")
    p_poller.add_argument("--wait", action="append", metavar="HOST:PORT",
                          help="before the first poll, wait up to 5 minutes "
                          "for this address to accept connections (repeatable)")
    p_poller.set_defaults(func=cmd_poller)

    p_health = sub.add_parser(
        "healthcheck", help="the image's health check: asks /healthz in the web "
        "container, and passes in the poller's")
    p_health.set_defaults(func=cmd_healthcheck)

    p_show = sub.add_parser("show", help="print a table from the model")
    p_show.add_argument("table", choices=["devices", "links", "subnets", "vlans", "endpoints"])
    p_show.set_defaults(func=cmd_show)

    p_web = sub.add_parser("web", help="serve the dashboard")
    p_web.add_argument("--host", default="0.0.0.0")
    p_web.add_argument("--port", type=int, default=8080)
    p_web.set_defaults(func=cmd_web)

    p_mcp = sub.add_parser("mcp", help="serve the read-only MCP tools over "
                           "stdio, for an assistant on this host (ADR-0004)")
    p_mcp.set_defaults(func=cmd_mcp)

    p_snap = sub.add_parser("snapshot",
                            help="write a self-contained break-glass HTML snapshot")
    p_snap.add_argument("--out", help="explicit output path "
                        "(default: timestamped file in PATCHBAY_SNAPSHOT_DIR)")
    p_snap.set_defaults(func=cmd_snapshot)

    p_backup = sub.add_parser("backup", help="copy the live database to PATH, "
                              "safe while the poller runs (mode 600)")
    p_backup.add_argument("path", help="file to write, or a directory to get a "
                          "timestamped file in")
    p_backup.add_argument("--force", action="store_true",
                          help="overwrite PATH if it exists")
    p_backup.set_defaults(func=cmd_backup)

    p_restore = sub.add_parser(
        "restore", help="replace the database with a backup, keeping the live "
        "password, setup state, and MCP token; stop the web service and the "
        "poller first")
    p_restore.add_argument("file", nargs="?", help="the backup to restore")
    p_restore.add_argument("--pre-upgrade", action="store_true",
                           help="restore the newest backup that an upgrade took")
    p_restore.add_argument("--with-backup-signin", action="store_true",
                           help="also take the backup's password, setup state, and MCP "
                           "token, instead of keeping the live ones; a backup without "
                           "a password leaves the live password or setup mode")
    p_restore.set_defaults(func=cmd_restore)

    p_settings = sub.add_parser("settings", help="import or export the settings file")
    which = p_settings.add_subparsers(dest="action", required=True)
    p_import = which.add_parser("import", help="make the settings match the file: adds, "
                                "changes, and removes")
    p_import.add_argument("path", nargs="?", help="the file to import (default: "
                          "PATCHBAY_SETTINGS_FILE, or settings.toml beside the database)")
    p_import.add_argument("--dry-run", action="store_true",
                          help="print the differences and change nothing")
    p_import.add_argument("--new-key", action="store_true",
                          help="if the key file is missing, make a new one, also when the "
                          "import changes nothing. What the missing one encrypted then stays "
                          "unreadable")
    p_import.set_defaults(func=cmd_settings_import)
    p_export = which.add_parser("export", help="write the settings as a settings file")
    p_export.add_argument("path", nargs="?", help="the file to write (default: print it)")
    p_export.add_argument("--force", action="store_true", help="overwrite PATH if it exists")
    p_export.set_defaults(func=cmd_settings_export)

    p_demo = sub.add_parser("demo", help="write a fictional demo network "
                            "(no credentials or real site needed)")
    p_demo.add_argument("--db", default="demo.db", help="where to write it "
                        "(default ./demo.db)")
    p_demo.add_argument("--force", action="store_true",
                        help="overwrite a non-demo database at --db")
    p_demo.set_defaults(func=cmd_demo)

    p_pin = sub.add_parser(
        "pin-ips", help="pin LibreNMS devices to their DNS addresses, as Sync all on "
        "Ops does (prints a plan by default)")
    p_pin.add_argument("--apply", action="store_true",
                       help="set LibreNMS's overwrite_ip to the DNS address on each "
                       "unpinned device and each pin patchbay set that differs from DNS, "
                       "with patchbay's LibreNMS token; never an override patchbay "
                       "didn't set, or a device marked Don't pin")
    p_pin.add_argument("--device", action="append", metavar="NAME",
                       help="only this LibreNMS device (repeatable)")
    p_pin.set_defaults(func=cmd_pin_ips)

    p_hash = sub.add_parser("hash-password",
                            help="hash a UI password for PATCHBAY_PASSWORD_HASH")
    p_hash.set_defaults(func=cmd_hash_password)

    p_access = sub.add_parser("access", help="the sign-in password kept in the database")
    which_access = p_access.add_subparsers(dest="access_command", required=True)
    p_setpw = which_access.add_parser(
        "set-password", help="set or replace the password (asks twice; also the fix for a "
                             "forgotten one). Ends every session")
    p_setpw.add_argument("--stdin", action="store_true",
                         help="read the password from the first line of standard input, "
                              "for scripts: " + ("podman exec -i patchbay" if stack.under_podman(os.environ)
                                                 else "docker compose exec -T patchbay")
                              + " patchbay access set-password --stdin")
    p_setpw.set_defaults(func=cmd_access_set_password)

    p_stack = sub.add_parser("stack", help="the stack file's own steps")
    which_stack = p_stack.add_subparsers(dest="stack_command", required=True)
    p_stack_init = which_stack.add_parser(
        "init", help="the init service: write the monitoring database's password once "
                     f"into {stack.SECRETS_DIR}, adopting {stack.ADOPT_VAR} if it is set")
    p_stack_init.set_defaults(func=cmd_stack_init)
    p_stack_proxy = which_stack.add_parser(
        "proxy", help="the debug-proxy service: forward port 8000 to the "
                      "monitoring engine's own UI")
    p_stack_proxy.set_defaults(func=cmd_stack_proxy)

    args = parser.parse_args(argv)
    # The database holds the session secret, the redaction key, and alert
    # transport URLs, and SQLite gives its -wal and -shm files the database's
    # mode; snapshots describe the network. Everything patchbay creates is
    # owner-only (#204). Snapshot delivery sets its own, readable mode.
    # Restored after, so a test that calls main() doesn't keep it.
    umask = os.umask(0o077)
    try:
        return args.func(args)
    except db.Missing as e:
        print(f"[fail] {args.command}: {e} ({e.path})", file=sys.stderr, flush=True)
        return 1
    finally:
        os.umask(umask)


if __name__ == "__main__":
    sys.exit(main())
