"""One poll cycle, shared by `patchbay poll` and the web app's Poll button
(#206). Each caller takes the poll lease, runs `run_cycle` on its own
connection, releases the lease, and then calls `deliver`. Keeping one copy
means the two can't drift: the button once skipped the per-source
normalize (#38) and handled a failed commit differently."""

from __future__ import annotations

import contextlib
import dataclasses
import faulthandler
import json
import logging
import os
import sqlite3
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Iterator, Mapping

from . import (alerting, chosen_roles, db, dns_fallback, limits, managed, settings_store,
               source_kinds)
from .collectors import PLUGIN_ERRORS, log_plugin_error, poll_mode
from .config import Settings, environment, load_settings
from .sources import hide, masker
from .vault import KeyProblem, protect_webhooks

log = logging.getLogger(__name__)

# How long the poll's own connection waits on another connection's lock.
# SQLite's 5 s default made a commit that met a long reader (a backup on
# slow storage) fail its source. Waiting longer has a cost: a commit that
# waits holds SQLite's PENDING lock, which turns away every new reader, so
# pages answer "busy" for as long as it waits. A failed commit now costs
# only that source until the next poll, so this stays short. run_cycle
# restores the connection's own value when it returns.
POLL_BUSY_TIMEOUT = 15.0

# How long one source's collect() may run in `patchbay poll` (#718).
# limits.poll_client ends all of a source's requests after POLL_S, so a source
# that is only slow has as long again for its own work and for what it writes.
SOURCE_LIMIT = 2 * limits.POLL_S
OUT_OF_TIME = 124       # the exit status of a poll that ended for this, as timeout(1)'s
RETRY_AFTER = 3600.0    # then the source isn't polled for this long
COLLECTING = "collecting"           # app_state: the source that a poll collects now
TIMEOUTS = "source_timeouts"        # app_state: {source: when a poll found that it ran out}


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
    """The CLI's echo: errors to stderr, the rest to stdout. A character that
    the terminal's encoding lacks must not end the poll."""
    out = sys.stderr if err else sys.stdout
    try:
        print(line, file=out, flush=True)
    except UnicodeEncodeError:
        print(line.encode("ascii", "backslashreplace").decode(), file=out, flush=True)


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
              service: str = settings_store.COMMAND, limit: float | None = None,
              asked: bool = False) -> Cycle:
    """Collect from each of `collectors`, normalize, and run alerting, all on
    `conn`, which the caller has leased. `configured` names every configured
    source, whichever ran (db.CONFIGURED_SOURCES). `full` is a poll of every
    configured source; only a full, failure-free cycle records its start.
    `limit` ends the whole process when a collect() runs for longer, so only a
    process that does nothing but this poll may pass one. `asked` says that a
    person started the poll (devices.restore_step).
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
        return _run(conn, settings, collectors, report, configured, full, normalize, service,
                    limit, asked)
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


def _restore(conn: sqlite3.Connection, settings, report: Report, since: float,
             asked: bool) -> None:
    """The restore step (#354): add again each device on Settings that the
    managed monitoring engine lacks, as on a new host after a restore. Runs
    after the pin step, with no transaction open, only when LibreNMS's
    collection landed. Never fails the poll."""
    from . import devices
    from .config import environment

    try:
        lines = devices.restore_step(conn, settings, environment(), since, asked)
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
    if device := last.get("device"):        # another credential for one device (#748)
        ok = last["state"] == "done"
        report.say(f"[{'ok]  ' if ok else 'warn]'} devices: the change of {device} to the SNMP "
                   f"credential {last['credential']} "
                   f"{'ended' if ok else 'failed'}: {last['reason']}", err=not ok)
    elif last["state"] == "done":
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


# --- a source that never finishes (#718) ------------------------------------------
#
# Python can't stop a thread, and SQLite isn't safe to clean up from another one
# while it runs. So the process ends: the system releases its locks, and SQLite
# undoes what the source wrote when the next connection opens. The next poll says
# which source it was, and leaves it out for a while.

def _marker(path: str) -> str:
    """The file that says that a poll ended because its source ran out of time. A
    poll that was stopped or killed leaves only the COLLECTING record."""
    return f"{path}.out-of-time"


def _read_marker(path: str) -> str:
    try:
        with open(_marker(path), encoding="utf-8") as f:
            return f.read()
    except (OSError, ValueError):
        return ""


@contextlib.contextmanager
def _time_limit(limit: float | None, path: str, name: str, record: str) -> Iterator[None]:
    """End the process if the body runs for longer than `limit` seconds. Uses no
    SQLite, and no lock of Python's own that the body could hold."""
    if limit is None:
        yield
        return

    def end() -> None:
        try:
            with contextlib.suppress(OSError):      # another user's, which can't be written
                os.unlink(_marker(path))
            with contextlib.suppress(OSError), open(_marker(path), "w", encoding="utf-8") as f:
                f.write(record)
            with contextlib.suppress(OSError):
                os.write(2, f"[fail] {name}: didn't finish within {limit / 60:g} minutes, so "
                            "this poll ends here. It is at:\n".encode())
                faulthandler.dump_traceback(2)
        finally:
            os._exit(OUT_OF_TIME)

    timer = threading.Timer(limit, end)
    timer.daemon = True
    timer.start()
    try:
        yield
    finally:
        timer.cancel()


def release_dead_lease(conn: sqlite3.Connection, path: str) -> None:
    """Give back the lease of a poll that ended itself, so that the next one
    doesn't wait until it lapses."""
    with contextlib.suppress(ValueError, TypeError, KeyError):
        db.release_poll_lease(conn, json.loads(_read_marker(path))["owner"])


def _timeouts(conn: sqlite3.Connection) -> dict[str, float]:
    try:
        return {n: float(at) for n, at in json.loads(db.get_state(conn, TIMEOUTS) or "{}").items()}
    except (ValueError, TypeError, AttributeError):
        return {}


def _find_timeout(conn: sqlite3.Connection, path: str) -> dict[str, float]:
    """The sources not to poll now, with one that ended the last poll added."""
    late, marker = _timeouts(conn), _read_marker(path)
    try:
        if marker and marker == db.get_state(conn, COLLECTING):
            name = json.loads(marker)["source"]
            # from now, not from when it ended: a poll without this source comes
            # first, also where cron polls once a day
            late[name] = db.now()
            db.set_state(conn, TIMEOUTS, json.dumps(late))
            db.record_poll_time(conn, name, SOURCE_LIMIT, ok=False)
            conn.execute("DELETE FROM app_state WHERE key = ?", (COLLECTING,))
            conn.commit()
        with contextlib.suppress(FileNotFoundError):    # also one that can't be read
            os.unlink(_marker(path))
    except (sqlite3.Error, OSError) as e:
        _rollback(conn)
        log.warning("the source that ended the last poll wasn't noted: %s", e)
    return {n: at for n, at in late.items() if 0 <= db.now() - at < RETRY_AFTER}


def _begin(conn: sqlite3.Connection, name: str) -> str:
    """Record which source is collected from now on. Committed on its own."""
    held = db.poll_lease_owner(conn)
    record = json.dumps({"source": name, "at": db.now(), "owner": held})
    try:
        db.set_state(conn, COLLECTING, record)
        late = _timeouts(conn)
        if late.pop(name, None) is not None:
            db.set_state(conn, TIMEOUTS, json.dumps(late))
        conn.commit()
    except sqlite3.Error as e:      # then nobody knows which source it was
        _rollback(conn)
        log.warning("couldn't record that %s is collected: %s", name, e)
    return record


def _in_order(collectors: Mapping[str, object]) -> list[tuple]:
    """The sources in the order to poll them (#718). Where two give a device the
    same name, the later one's fields win, so `monitoring` sources go first: a
    source that knows the hardware wins whatever its name. The rest go by name."""
    built_in = source_kinds.built_in()

    def key(item):
        name, collector = item
        kind = built_in[name].kind if name in built_in else source_kinds.kind_of(collector)
        return kind != source_kinds.MONITORING, name
    return sorted(collectors.items(), key=key)


def _text(value: object) -> str:
    """str() of what a plugin returned or raised, whose own __str__ can fail."""
    try:
        return str(value)
    except Exception:
        return type(value).__name__


def _run(conn, settings, collectors, report, configured, full, normalize, service,
         limit, asked) -> Cycle:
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
                         prune_declared=settings.declarations_readable,
                         authoritative_aliases=settings.authoritative_aliases,
                         authoritative_links=settings.authoritative_links,
                         pass_through=settings.pass_through)

    def record_failure(name: str, collector, started: float) -> None:
        # committed at once: the next collector fetches before it writes,
        # and must not fetch holding this write's lock (#109). Never raises:
        # the record of one source must not cost the others their poll
        try:
            db.record_poll_time(conn, name, time.monotonic() - started,
                                ok=False, mode=poll_mode(collector, settings))
            _commit(conn, report, name)
        except Exception as e:
            _rollback(conn)
            report.say(f"[warn] {name}: its failure wasn't recorded: {type(e).__name__}", err=True)

    late = _find_timeout(conn, settings.db_path)
    for name, collector in _in_order(collectors):
        # someone who polls it alone doesn't wait, except in the web app: there,
        # nothing would end it if it hangs again
        if name in late and (full or limit is None):
            left = max(1, round((late[name] + RETRY_AFTER - db.now()) / 60))
            report.say(f"[fail] {name}: ran out of time, so patchbay doesn't poll it for "
                       f"{left} more minute{'' if left == 1 else 's'}. To try it now, run "
                       f"`patchbay poll --source {name}`", err=True)
            ok = False
            continue
        record = _begin(conn, name)
        started, began = time.monotonic(), db.now()
        try:
            # a server can echo what it was sent (#644)
            mask = masker(settings, name) if name in settings.plugins else None
            try:
                with (db.writing_as(name, mask, present=configured,
                                    kind=source_kinds.kind_of(collector)),
                      _time_limit(limit, settings.db_path, name, record)):
                    summary = collector.collect(settings, conn)
            finally:
                conn.row_factory = sqlite3.Row      # a plugin can have changed it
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
                why = hide(_text(e), settings, name)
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
            report.say(f"[ok]   {name}: {hide(_text(summary), settings, name)}")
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
        _restore(conn, settings, report, poll_started, asked)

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
        conn.execute("DELETE FROM app_state WHERE key = ?", (COLLECTING,))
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
    except Exception as e:      # what each source collected has landed already
        _rollback(conn)
        log.warning("the poll record wasn't saved", exc_info=True)
        report.say(f"[fail] poll record: {type(e).__name__}", err=True)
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
