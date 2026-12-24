"""One poll cycle, shared by `patchbay poll` and the web app's Poll button
(#206). Each caller takes the poll lease, runs `run_cycle` on its own
connection, releases the lease, and then calls `deliver`. Keeping one copy
means the two can't drift: the button once skipped the per-source
normalize (#38) and handled a failed commit differently."""

from __future__ import annotations

import contextlib
import dataclasses
import json
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from typing import Callable, Mapping

from . import alerting, chosen_roles, db, dns_fallback, managed, settings_store, source_kinds
from .collectors import PLUGIN_ERRORS, log_plugin_error, poll_mode
from .config import Settings, environment, load_settings
from .sources import hide, masker
from .vault import KeyProblem, protect_webhooks


# How long the poll's own connection waits on another connection's lock.
# SQLite's 5 s default made a commit that met a long reader (a backup on
# slow storage) fail its source. Waiting longer has a cost: a commit that
# waits holds SQLite's PENDING lock, which turns away every new reader, so
# pages answer "busy" for as long as it waits. A failed commit now costs
# only that source until the next poll, so this stays short. run_cycle
# restores the connection's own value when it returns.
POLL_BUSY_TIMEOUT = 15.0


class Report:
    """The cycle's lines, as /ops shows them. `echo` sees each line as it is
    said, with whether it is an error: the CLI prints it, the web app
    doesn't."""

    def __init__(self, lines: list[str] | None = None,
                 echo: Callable[[str, bool], None] | None = None) -> None:
        self.lines: list[str] = list(lines or [])
        self._echo = echo

    def say(self, line: str, err: bool = False) -> None:
        self.lines.append(line)
        if self._echo:
            self._echo(line, err)


def print_line(line: str, err: bool) -> None:
    """The CLI's echo: errors to stderr, the rest to stdout."""
    print(line, file=sys.stderr if err else sys.stdout, flush=True)


@dataclass
class Cycle:
    """What a cycle leaves for its caller. `ok` is False once any collector,
    commit, or the closing normalize failed. `started` is the start to record
    as the last complete poll (db.last_poll_started), or None for a partial
    or failed one, which keeps the previous start. `notes` are the alert
    notifications to deliver after the lease is released. `ran` is False when
    the cycle refused to start: it must not be recorded as a poll, or
    /healthz would call a poller that collects nothing alive."""
    ok: bool
    started: float | None
    notes: list[alerting.Notification] = field(default_factory=list)
    ran: bool = True


def current_settings(conn: sqlite3.Connection, report: Report, service: str) -> Settings:
    """The settings for a cycle, read once the caller holds the lease: a
    poll can wait minutes for it, and a change saved meanwhile counts.
    `service` is whose environment this is (settings_store.ensure). The
    first poll on a database seeds its settings (ADR-0005). A settings file
    that can't be used is no more an empty one than the database is: what it
    declares would be deleted, so run_cycle refuses these settings."""
    try:
        settings_store.ensure(conn, environment(), service)
    except settings_store.BadSettings:
        pass        # load_settings warns about the file below
    except (sqlite3.Error, settings_store.DeclarationReadError) as e:
        report.say(f"[warn] settings: {e}", err=True)
    with contextlib.suppress(sqlite3.Error, KeyProblem):    # each start says why it can't
        protect_webhooks(conn, environment())
    settings = load_settings()
    with contextlib.suppress(sqlite3.Error):    # Ops adds it too, when someone opens it
        if managed.offer(conn, settings):
            conn.commit()
    for w in settings.parse_warnings:
        report.say(f"[warn] {w}", err=True)
    if any(w.endswith(settings_store.BLOCKED) for w in settings.parse_warnings):
        return dataclasses.replace(settings, declarations_readable=False)
    return settings


def _rollback(conn: sqlite3.Connection) -> None:
    with contextlib.suppress(sqlite3.Error):   # nothing left to undo
        conn.rollback()


def _commit(conn: sqlite3.Connection, report: Report, what: str) -> bool:
    """Commit, or roll back and say why. A commit that outwaits the busy
    timeout used to raise out of the cycle and skip every later collector,
    alerting, and the poll record (#206)."""
    try:
        conn.commit()
        return True
    except sqlite3.Error as e:
        _rollback(conn)
        report.say(f"[fail] {what}: commit: {e}", err=True)
        return False


def run_cycle(conn: sqlite3.Connection, settings, collectors: Mapping[str, object],
              report: Report, *, configured: list[str], full: bool,
              service: str = settings_store.COMMAND) -> Cycle:
    """Collect from each of `collectors`, normalize, and run alerting, all on
    `conn`, which the caller has leased. `configured` names every configured
    source, whichever ran (db.CONFIGURED_SOURCES). `full` is a poll of every
    configured source; only a full, failure-free cycle records its start.
    Commits its own work and raises only on a non-database error outside a
    collector, as before. Runs nothing when the settings couldn't be read:
    normalizing without them would retire aliases and draw a map without
    the declared cables."""
    from .normalize import normalize

    if not settings.declarations_readable:
        report.say("[fail] poll: patchbay can't read its settings, so it didn't poll",
                   err=True)
        return Cycle(ok=False, started=None, ran=False)

    prior = conn.execute("PRAGMA busy_timeout").fetchone()[0]
    conn.execute(f"PRAGMA busy_timeout = {int(POLL_BUSY_TIMEOUT * 1000)}")
    try:
        return _run(conn, settings, collectors, report, configured, full, normalize, service)
    finally:
        with contextlib.suppress(sqlite3.Error):
            conn.execute(f"PRAGMA busy_timeout = {int(prior)}")


def _pin(conn: sqlite3.Connection, settings, report: Report,
         since: float) -> dict | None:
    """The pin step (#307, #309): set LibreNMS's overwrite_ip from DNS, for
    the device list this cycle collected. Runs only while the mode "Pin
    LibreNMS devices to their DNS addresses" isn't off, between the closing
    normalize's commit and the poll record, so no transaction is open while
    it waits on DNS and on LibreNMS. Returns the state to save, or None to
    keep the last one. A refused or failed write never fails the poll."""
    from . import pin_ips

    try:
        step = pin_ips.poll_step(conn, settings, since)
    except (pin_ips.Unavailable, sqlite3.Error) as e:
        _rollback(conn)
        report.say(f"[warn] pin: {hide(str(e), settings, 'librenms')}", err=True)
        return None
    except Exception as e:      # a bug in the pin step must not fail the poll
        _rollback(conn)
        report.say(f"[warn] pin: {type(e).__name__}", err=True)
        return None
    for line in step.lines:
        report.say(line, err=line.startswith("[warn]"))
    return step.state


def _restore(conn: sqlite3.Connection, settings, report: Report, since: float) -> None:
    """The restore step (#354): add again each device on Settings that the
    managed monitoring engine lacks, as on a new host after a restore. Runs
    after the pin step, with no transaction open, only when LibreNMS's
    collection landed. Never fails the poll."""
    from . import devices
    from .config import environment

    try:
        lines = devices.restore_step(conn, settings, environment(), since)
    except sqlite3.Error as e:
        _rollback(conn)
        report.say(f"[warn] devices: {e}", err=True)
        return
    except Exception as e:      # a bug in the restore step must not fail the poll
        _rollback(conn)
        report.say(f"[warn] devices: {type(e).__name__}", err=True)
        return
    for line in lines:
        report.say(line, err=line.startswith("[warn]"))


def _snmp_rotation(conn: sqlite3.Connection, report: Report) -> None:
    """Record how a change of an SNMP credential's secret ended in the
    monitoring engine, and save the new secret when it was done (#415),
    before the restore step adds a device with it. Never fails the poll."""
    from . import snmp_rotation

    try:
        last = snmp_rotation.finish(conn)
    except sqlite3.Error as e:
        _rollback(conn)
        report.say(f"[warn] devices: {e}", err=True)
        return
    except Exception as e:      # a bug here must not fail the poll
        _rollback(conn)
        report.say(f"[warn] devices: SNMP credential change: {type(e).__name__}", err=True)
        return
    if last is None:
        return
    if last["state"] == "done":
        report.say(f"[ok]   devices: the monitoring engine changed the secret of the SNMP "
                   f"credential {last['credential']}: {last['reason']}")
    elif last["state"] == "unsaved":
        report.say(f"[warn] devices: the monitoring engine changed the secret of the SNMP "
                   f"credential {last['credential']}, and patchbay didn't save it: "
                   f"{last['reason']}", err=True)
    else:
        report.say(f"[warn] devices: the monitoring engine kept the old secret of the SNMP "
                   f"credential {last['credential']}: {last['reason']}", err=True)


def _acknowledge(settings, report: Report) -> None:
    """Tell the managed monitoring engine that this poll used the token in
    its link file (rotation.acknowledge). Never fails the poll."""
    from . import rotation

    try:
        token_id = rotation.acknowledge(settings)
    except OSError as e:
        report.say(f"[warn] librenms: couldn't acknowledge the engine's API token: "
                   f"{e.strerror or type(e).__name__}", err=True)
        return
    except Exception as e:      # a bug here must not fail the poll
        report.say(f"[warn] librenms: acknowledgment: {type(e).__name__}", err=True)
        return
    if token_id is not None:
        report.say(f"[ok]   librenms: acknowledged the engine's API token (id {token_id})")


def _waits(conn: sqlite3.Connection, settings, name: str, error: BaseException):
    """config_backup.Waiting where the source's failure is the expected one of
    a managed config backup engine that has no device to back up (#672), or
    that can't read a login's password (`broken`), else None."""
    from . import config_backup

    backup = any(m.role == "config-backup" and m.source == name and m.state == "polled"
                 for m in getattr(settings, "managed", ()))
    if not backup:
        return None
    return config_backup.waiting_for(conn, environment(), settings, error)


def _config_backup(conn: sqlite3.Connection, settings, report: Report) -> None:
    """Write the managed config backup engine's device list and config from
    the logins on Settings (#356). Never fails the poll, and never quotes a
    password: Status names devices and logins only."""
    from . import config_backup

    try:
        done = config_backup.write(conn, environment(), settings)
    except (sqlite3.Error, settings_store.DeclarationReadError) as e:
        _rollback(conn)
        report.say(f"[warn] config backup engine: {e}", err=True)
        return
    except Exception as e:      # a bug here must not fail the poll
        _rollback(conn)
        report.say(f"[warn] config backup engine: {type(e).__name__}", err=True)
        return
    if done.why and not done.quiet:
        report.say(f"[warn] config backup engine: {done.why}", err=True)
    for device, why in done.left_out.items():
        report.say(f"[warn] config backup engine: {device} isn't in its device list: {why}",
                   err=True)
    if done.state == "written":
        report.say(f"[ok]   config backup engine: wrote its device list "
                   f"({done.devices} device{'' if done.devices == 1 else 's'})")
    # each device whose SSH host key changed, or that the engine couldn't
    # read one from (#425): the engine sends neither one a login. The
    # fingerprints that patchbay expected are recorded here, and a key that
    # changed without a forget request warns (#460)
    from . import backup_state, host_keys
    lines: list[str] = []
    try:
        view = host_keys.read(settings, conn=conn)
        lines = host_keys.warnings(view)
        # and each device whose login or model someone has to fix (#682)
        lines += backup_state.warnings(
            backup_state.read(conn, environment(), settings, view) if view else None)
        host_keys.record(conn, view)
    except sqlite3.Error as e:
        _rollback(conn)
        lines.append(f"host keys: couldn't record the fingerprints ({e})")
    except Exception as e:      # a bug here must not fail the poll
        _rollback(conn)
        lines.append(f"host keys: {type(e).__name__}")
    for line in lines:
        report.say(f"[warn] config backup engine: {line}", err=True)


def _record_rotations(conn: sqlite3.Connection, report: Report) -> None:
    """The history's line for each rotation that ended (#353), in the poll
    record's transaction. A database error rolls that back, as any other."""
    from . import rotation

    try:
        rotation.record_outcomes(conn)
    except sqlite3.Error:
        raise
    except Exception as e:      # a bug here must not fail the poll
        report.say(f"[warn] rotation history: {type(e).__name__}", err=True)


# {a plugin's entry point: its name}, from when it last loaded. One that fails
# to load can't say its name (#643).
PLUGIN_NAMES = "plugin_names"


def _broken(conn: sqlite3.Connection) -> list[str]:
    """The plugins that are installed and don't work now: one that fails to
    load, or whose configured() raised. Their rows wait for them. If patchbay
    never saw one load, any plugin that it knows and that isn't here now can be
    it."""
    from . import collectors

    found = collectors.plugins()
    try:
        names = json.loads(db.get_state(conn, PLUGIN_NAMES) or "{}")
    except ValueError:
        names = {}
    names = {p["name"]: p["collector"] or names.get(p["name"]) for p in found}
    db.set_state(conn, PLUGIN_NAMES, json.dumps({k: v for k, v in sorted(names.items()) if v}))
    broken = set(collectors.failed_checks())
    for p in found:
        if p["error"]:
            name = names[p["name"]]
            broken |= {name} if name else (
                set(source_kinds.read(conn).sources) - set(collectors.all_collectors()))
    return sorted(broken)


def _saved_as(conn: sqlite3.Connection) -> dict[str, str]:
    """What the saved sources are now (db.POLLED_AS)."""
    from .source_view import saved_as
    try:
        return saved_as(settings_store.read(conn))
    except (settings_store.DeclarationReadError, sqlite3.Error):
        return {}


def _run(conn, settings, collectors, report, configured, full, normalize, service) -> Cycle:
    ok = True
    landed: set[str] = set()
    # every row this poll refreshes has a last_seen at or after this, so a
    # reader can tell what the poll didn't see again
    poll_started = db.now()
    waiting: dict[str, str] = {}
    saved_as = _saved_as(conn)      # now: a save while this poll runs isn't what it reads

    def run_normalize() -> str:
        return normalize(conn, settings.aliases, settings.unmanaged,
                         settings.links, settings.vlan_filters,
                         prune_declared=settings.declarations_readable)

    def record_failure(name: str, collector, started: float) -> None:
        # committed at once: the next collector fetches before it writes,
        # and must not fetch holding this write's lock (#109). Never raises
        # (db.record_poll_time logs its own database errors).
        db.record_poll_time(conn, name, time.monotonic() - started,
                            ok=False, mode=poll_mode(collector, settings))
        _commit(conn, report, name)

    for name, collector in sorted(collectors.items()):
        started, began = time.monotonic(), db.now()
        try:
            # a server can echo what it was sent (#644)
            mask = masker(settings, name) if name in settings.plugins else None
            with db.writing_as(name, mask, present=configured):
                summary = collector.collect(settings, conn)
            if mask:
                db.mask_raw(conn, name, began, mask)
            # with its rows, and before the normalize pass that ranks them
            source_kinds.record(conn, name, collector)
            # in the collection's own transaction (#183): freshness counts a
            # collection only once its data has landed
            db.record_source_success(conn, name, began)
            db.record_poll_time(conn, name, time.monotonic() - started,
                                mode=poll_mode(collector, settings))
        except PLUGIN_ERRORS as e:  # one failing source must not block the others
            _rollback(conn)  # ...and must not commit half a collection
            waits = _waits(conn, settings, name, e)
            if waits and not waits.broken:
                waiting[name] = waits.text
                report.say(f"[wait] {name}: {waits.text}")
                continue
            if waits:       # a fault: say what to do, not that it was refused
                why = waits.text
            elif isinstance(e, SystemExit):
                # only a plugin exits. Its message can hold a credential that
                # `hide` doesn't know, so nothing shows it
                log_plugin_error("collector %r: collect() called sys.exit()", name, e)
                why = "the plugin called sys.exit() (the server log has more)"
            else:   # error text can echo a source URL with its credentials
                why = hide(str(e), settings, name)
            report.say(f"[fail] {name}: {why}", err=True)
            ok = False
            record_failure(name, collector, started)
            continue
        # normalize inside the SAME transaction as the source (#38): pages
        # read whatever is committed, and a collector's raw writes briefly
        # held alias-named duplicate links until an end-of-cycle normalize
        # landed, visible as two parallel cables mid-poll. A normalize bug
        # must not discard the source's data, so it gets a savepoint: on
        # failure the collection still commits, merely unnormalized until
        # the next healthy pass.
        try:
            conn.execute("SAVEPOINT pre_normalize")
        except sqlite3.Error as e:
            _rollback(conn)
            report.say(f"[fail] {name}: {e}", err=True)
            ok = False
            record_failure(name, collector, started)
            continue
        try:
            run_normalize()
            conn.execute("RELEASE pre_normalize")
        except Exception as e:
            try:
                conn.execute("ROLLBACK TO pre_normalize")
                conn.execute("RELEASE pre_normalize")
            except sqlite3.Error:
                # some errors (a full disk, an I/O error) end the whole
                # transaction themselves: the collection is gone with it
                _rollback(conn)
                report.say(f"[fail] {name}: normalize: {e}", err=True)
                ok = False
                record_failure(name, collector, started)
                continue
            with contextlib.suppress(Exception):    # it may be what failed
                chosen_roles.apply(conn)
            report.say(f"[warn] normalize after {name}: {e}", err=True)
        if _commit(conn, report, name):   # each source lands atomically
            landed.add(name)
            report.say(f"[ok]   {name}: {hide(str(summary), settings, name)}")
        else:
            # no failed-run record: its commit would wait out the same lock
            ok = False

    try:  # the closing pass is the one whose summary the cycle reports
        summary = run_normalize()
        if _commit(conn, report, "normalize"):
            report.say(f"[ok]   normalize: {summary}")
        else:
            ok = False
    except Exception as e:  # a normalize bug must not discard the cycle
        _rollback(conn)
        report.say(f"[fail] normalize: {e}", err=True)
        ok = False

    # the pin step needs only LibreNMS's device list from this cycle;
    # phpIPAM, when set up, is shown beside DNS and never blocks it (#309)
    pinned = None
    pinning = "librenms" in configured
    if pinning and settings.librenms_pin_ips in ("once", "follow"):
        if "librenms" in landed:
            pinned = _pin(conn, settings, report, poll_started)
        elif "librenms" in collectors:
            report.say("[warn] pin: skipped, because this poll has no new data from "
                       "librenms", err=True)

    # a new SNMP secret that the engine took, before the restore step uses it (#415)
    _snmp_rotation(conn, report)

    # a device that patchbay has and the managed engine lacks goes back (#354)
    if "librenms" in landed:
        _restore(conn, settings, report, poll_started)

    # the engine revokes a token it replaced only once a poll has used the
    # new one (#353)
    if "librenms" in landed:
        _acknowledge(settings, report)

    _config_backup(conn, settings, report)

    notes: list[alerting.Notification] = []
    try:
        # before the record of what it polled, and saved with it: a poll that
        # found the database too busy at its start hasn't noted this (#672)
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        settings_store.write_env_sources(conn, environment(), service)
        db.save_configured_sources(conn, configured, _broken(conn))
        # a source that this poll didn't run keeps what the last one said
        db.set_state(conn, db.WAITING_SOURCES, json.dumps(
            {**{n: w for n, w in db.waiting_sources(conn).items() if n not in collectors},
             **waiting}))
        db.set_state(conn, db.POLLED_AS, json.dumps(
            {**{n: i for n, i in db.polled_as(conn).items() if n not in collectors},
             **{n: i for n, i in saved_as.items() if n in collectors}}))
        _record_rotations(conn, report)
        if pinned is not None:
            db.set_state(conn, db.PIN_STATE_KEY, json.dumps(pinned))
        elif not pinning or settings.librenms_pin_ips == "off":
            conn.execute("DELETE FROM app_state WHERE key = ?", (db.PIN_STATE_KEY,))
        for line in dns_fallback.save(conn, settings):
            report.say(line, err=True)
        # the alert lifecycle (ADR-0003): the poll is when patchbay notices,
        # so the poll is what raises, clears, and timestamps
        try:
            notes = alerting.run(conn, settings)
        except Exception as e:
            report.say(f"[warn] alerting: {e}", err=True)
        # only a full poll in which every collector and the closing pass
        # succeeded vouches for every source's rows: a partial or failed one
        # keeps the previous start (db.last_poll_started)
        db.save_last_poll(conn, report.lines, poll_started if full and ok else None)
        conn.commit()
    except sqlite3.Error as e:
        # alerting's state rolled back with it: its notifications must not
        # leave, or the next cycle raises and sends them again
        _rollback(conn)
        report.say(f"[fail] poll record: commit: {e}", err=True)
        ok, notes = False, []
    return Cycle(ok=ok, started=poll_started if full and ok else None, notes=notes)


def deliver(settings, notes: list[alerting.Notification], report: Report) -> None:
    """Send the cycle's notifications, then take the snapshot on critical
    (#66). Runs after the poll's transaction has committed and its lease is
    released, so a slow or unreachable receiver never holds the database.
    Neither step fails the poll."""
    try:
        from .transports import WebhookDispatcher

        dispatcher = WebhookDispatcher(settings.db_path)
        alerting.dispatch(notes, dispatcher)
        for line in dispatcher.lines:  # never carries a URL (transports._redact)
            report.say(line, err=line.startswith("[warn]"))
    except Exception as e:
        report.say(f"[warn] alert dispatch: {type(e).__name__}", err=True)
    # after dispatch, so a notification never waits on the renderer; a
    # failure is recorded, never the poll's. Every crit counts, routed or
    # not; a silenced one produced no note.
    try:
        from .snapshot import take_alert_snapshot
    except ImportError:  # no web extra installed: snapshots unavailable
        return
    for line in take_alert_snapshot(settings, notes):
        report.say(line, err=line.startswith("[warn]"))
