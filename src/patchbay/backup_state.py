"""How each device's config backups stand with the managed config backup
engine, in plain words (#682).

One answer for **Configs**, **Settings > Devices**, **Ops**, setup, and the
poll, so they never disagree. It comes from files that the engine writes and
patchbay reads (config_repo.py, host_keys.py): the device's last run, with
the class of the error that Oxidized raised, and how the engine stands with
its SSH host key. Nothing here sends a request or writes.

**What the words are made of.** Only patchbay's own text, names from its
settings, and for an error that patchbay doesn't know, the error's class,
which the hook and config_repo limit to letters, digits, `:` and `_`. The
error's text never gets here: the hook (images/config-backup/status.sh) drops
it, since Oxidized quotes what the device sent, which can echo a password.

**What Oxidized can and can't tell apart.** It names a refused login, a
refused connection, no route, a timeout, and a changed host key. It has no
error for a refused enable password: it signs in, sends the password, and
waits for a prompt that never comes, exactly as with a wrong model or a slow
device. So the text for that names each of them, and says "may".
"""
from __future__ import annotations

import os
import sqlite3
import time
from dataclasses import dataclass, replace
from typing import Any, Mapping
from urllib.parse import quote

from . import config_backup, config_repo, host_keys

# How long a device that the engine just got, or got again after a change,
# may take to run before that counts as trouble: Oxidized's own interval
GRACE_S = 3600
# how long with no run ended, of any device, before patchbay says that a device
# that waits is slow (#699): a normal run takes well under this
SLOW_S = 120
# Oxidized's `timelimit`, which patchbay's config leaves as it is: a run that it
# stopped began this long before it ended
RUN_LIMIT_S = 300

OK, FIRST, AGAIN, WAITING, FAILED = "ok", "first", "again", "waiting", "failed"

LABELS = {OK: "backed up", FIRST: "waiting for its first backup",
          AGAIN: "waiting for its next try", WAITING: "not backing up",
          FAILED: "last backup failed"}

UNREACHABLE = ("Errno::EHOSTUNREACH", "Errno::ENETUNREACH", "Errno::EHOSTDOWN",
               "Errno::ENETDOWN", "SocketError", "Socket::ResolutionError")
TIMEOUT = ("Errno::ETIMEDOUT", "Net::SSH::ConnectionTimeout")
CLOSED = ("Errno::ECONNRESET", "Errno::EPIPE", "Errno::ECONNABORTED", "IOError", "EOFError",
          "Net::SSH::Disconnect", "Net::SSH::Timeout")
HOST_KEY = ("Net::SSH::HostKeyMismatch", "Net::SSH::HostKeyUnknown", "Net::SSH::HostKeyRevoked",
            "Net::SSH::HostKeyError")


@dataclass(frozen=True)
class Reason:
    """Why a run failed. `kind`: login, enable, model, unreachable, timeout,
    closed, host_key, or unknown. `short` completes "sw1: ..."; `more` is
    one or two sentences on what to do. `fix`: which setting to open: login,
    device, host_key, or empty when it isn't a setting."""
    kind: str
    short: str
    more: str = ""
    fix: str = ""


def reason(status: str, error: str = "", hint: str = "", login: str = "",
           enable: bool | None = None) -> Reason:
    """The words for a failed run. LOGIN: the device's login, by name.
    ENABLE: whether that login has an enable password, None when patchbay
    can't tell. An error that patchbay doesn't know is said to be unknown,
    never guessed."""
    named = f"the login {login}" if login else "its login"
    if status == "timelimit":       # Oxidized keeps an older error beside it
        return Reason("timeout", "the backup took too long, and the engine stopped it",
                      "Its model may be wrong, or the device may be very slow.", "device")
    if hint == "login" or error == "Net::SSH::AuthenticationFailed":
        return Reason("login", f"the device refused {named}",
                      "Check its user name and password, and that the device accepts a "
                      "password over SSH.", "login")
    if error in HOST_KEY:
        if error == "Net::SSH::HostKeyMismatch":
            return Reason("host_key", "its SSH host key changed, so the engine sent no login",
                          "Check the new key's fingerprint before you trust it.", "host_key")
        return Reason("host_key", "the engine doesn't trust its SSH host key, and sent no login",
                      "", "host_key")
    if error == "Errno::ECONNREFUSED":
        return Reason("unreachable", "the device refused the connection on port 22",
                      "Check that SSH is on, and that the address is right.")
    if error in UNREACHABLE:
        return Reason("unreachable", "the engine couldn't reach the device",
                      "Check that it is on, and that the address is right.")
    if error in TIMEOUT:
        return Reason("timeout", "the device didn't answer in time",
                      "Check that it is on, that its address is right, and that no firewall "
                      "blocks SSH from the engine.")
    if error == "Timeout::Error":
        if enable:
            return Reason("enable", "the engine signed in, and then the device stopped answering",
                          "The device may have refused the enable password, or its model may be "
                          "wrong. The engine can't tell which.", "login")
        return Reason("model", "the engine signed in, and then the device stopped answering",
                      "Its model may be wrong, or it may ask for an enable password that the "
                      "login doesn't have. The engine can't tell which.", "device")
    if error == "Oxidized::PromptUndetect":
        return Reason("model", "the engine signed in, but didn't recognize the device's prompt",
                      "Its model may be wrong.", "device")
    if error == "Oxidized::SSH::NoShell":
        return Reason("login", "the engine signed in, but the device gave it no command line",
                      f"Check what {named} may do on the device.", "login")
    if error in CLOSED:
        return Reason("closed", "the device closed the connection",
                      "It may allow no more sessions now, or it may have refused the login. "
                      "The engine can't tell which.")
    if error:
        return Reason("unknown", f"the backup failed, and patchbay doesn't know why ({error})",
                      "The engine's log has more.")
    if status == "no_connection":
        # an Oxidized of your own, whose web API has no more to say
        return Reason("unknown", "the engine couldn't connect or sign in",
                      "It didn't say which. The engine's log has more.")
    return Reason("unknown", "the backup failed, and the engine didn't say why",
                  "The engine's log has more.")


# not a failure yet: a run that hasn't ended says nothing (#699)
SLOW = Reason("model", "the backup is taking longer than usual",
              "Its model may be wrong, though a slow device, or an earlier try that the engine "
              "is still finishing, can take this long too.", "device")
# the same while more than one device waits: Oxidized usually tries one at a
# time, and nothing says which one holds up the others
SHARED = Reason("model", "the engine tries one device at a time, and one is taking long",
                "If this device's model is wrong, change it.", "device")


@dataclass(frozen=True)
class State:
    """One device's config backups. `state`: ok (the last run succeeded, with
    the login, model, and address that the engine has for it now), first (never
    ran, and may still), again (one of those changed since its last run, and it
    may still run), waiting (the engine can't try it:
    `why` says why), or failed. `bad`: someone should look."""
    name: str
    state: str
    why: Reason | None = None
    end: float | None = None        # when the last run ended
    href: str = ""                  # where to fix it
    fix: str = ""                   # that link's words

    @property
    def label(self) -> str:
        return LABELS[self.state]

    @property
    def bad(self) -> bool:
        return self.state in (WAITING, FAILED)

    @property
    def text(self) -> str:
        """One or two sentences, without the device's name."""
        if self.why is None:
            return {FIRST: "The engine hasn't tried it yet.",
                    AGAIN: "Something changed since its last try. The engine "
                           "tries it again soon."}.get(self.state, "")
        s = self.why.short
        return f"{s[:1].upper()}{s[1:]}." + (f" {self.why.more}" if self.why.more else "")


# what keeps a device out of the engine's list, or its login from the device
# (host_keys.Device.state). One that is `unexpected` is still backed up.
KEYS = {
    "unknown_model": Reason("model", "the engine has no such model, so it doesn't try the device",
                            "Pick one of the engine's models.", "device"),
    "waiting": Reason("unreachable", "the engine couldn't read its SSH host key, so it doesn't "
                      "send a login", "Check that the device is on, that its address is right, "
                      "and that SSH is on.", "host_key"),
    "refused": Reason("host_key", "it presented another SSH host key than the one you confirmed, "
                      "so the engine sends no login", "", "host_key"),
}


def _links(doc: Mapping[str, Any], device: str, login: str) -> dict[str, tuple[str, str]]:
    from .settings_nav import url

    at = next((i for i, e in enumerate(doc.get("logins", ()), 1) if e["name"] == login), None)
    name = quote(device, safe="")
    return {"login": (url("logins") + (f"#login-{at}" if at else ""),
                      f"Fix the login {login}" if login else "Fix the login"),
            "device": (f"{url('devices')}?edit={name}#device-{name}-edit", "Change its model"),
            "host_key": (f"{url('logins')}#hostkeys", "See its SSH host key")}


def one(name: str, run: config_repo.Run | None, key: host_keys.Device | None = None,
        login: str = "", enable: bool | None = None, written: float | None = None,
        now: float | None = None, links: Mapping[str, tuple[str, str]] | None = None,
        ended: float | None = None) -> State:
    """The state of one device of the engine's list. WRITTEN: when patchbay
    last changed that list. ENDED: when the newest run of any device ended."""
    now = time.time() if now is None else now
    listed = key.listed if key is not None else None
    if listed is not None and listed > now:
        listed = None       # the engine's clock was set back since: it says nothing
    end = run.end if run is not None else None

    def told(state: str, why: Reason) -> State:
        href, fix = (links or {}).get(why.fix, ("", ""))
        return State(name, state, why, end, href, fix)

    def pending(state: str) -> State:
        """No run of the line that the engine has now has ended: say so
        sooner than GRACE_S when it takes long. Another device's run that
        ended shows that the engine was busy until then. An engine image that
        doesn't say `listed` may not have the device at all."""
        if listed is not None and now - max(listed, written or 0, ended or 0) >= SLOW_S:
            return told(state, SLOW)
        return State(name, state, end=end)

    if key is not None and key.state in KEYS:
        return told(WAITING, KEYS[key.state])
    if run is None or run.status == "never":
        started = listed if listed is not None else written
        if started is not None and now - started >= GRACE_S:
            return told(WAITING, Reason(
                "unknown", "the engine hasn't tried it in over an hour",
                "The engine's log may say why."))
        return pending(FIRST)
    if run.status == "success":
        # one from before the engine got a changed login, model, or address says
        # nothing about what the device has now
        if listed is None or end is None or end >= listed:
            return State(name, OK, end=end)
        if now - listed < GRACE_S:
            return pending(AGAIN)
        return told(WAITING, Reason(
            "unknown", "the engine hasn't tried it in over an hour, since it last changed",
            "The engine's log may say why."))
    if key is not None and key.state == "forgetting":    # then the engine tries it again
        return State(name, AGAIN, end=end)
    # the engine put a changed login, model, or address in Oxidized's list
    # after that run, so the run says nothing about it. An engine image from
    # before #682 doesn't say, and tries again at its next round.
    # A run that the engine stopped for its time began long before it ended,
    # so it may have begun before the change too.
    began = end - RUN_LIMIT_S if end is not None and run.status == "timelimit" else end
    if listed is not None and (began is None or began <= listed) and now - listed < GRACE_S:
        return pending(AGAIN)
    return told(FAILED, reason(run.status, run.error, run.hint, login, enable))


def _enables(conn: sqlite3.Connection, saved: Mapping[str, tuple[str, str]],
             env: Mapping[str, str]) -> dict[str, bool]:
    """login -> whether it has an enable password; one that can't be opened
    is left out."""
    from . import settings_store
    from .vault import KeyProblem, Vault

    vault, out = Vault(env), {}
    for login, (sealed, *_) in saved.items():
        try:
            out[login] = settings_store.open_login_all(vault, login, sealed)[2] is not None
        except KeyProblem:
            pass
    return out


def read(conn: sqlite3.Connection, env: Mapping[str, str], settings: Any,
         keys: host_keys.View | None = None, configs_dir: str | None = None,
         now: float | None = None) -> dict[str, State] | None:
    """name -> State for each device in the list that patchbay wrote for the
    managed engine, or None when patchbay doesn't write that engine's files
    or can't read them: then patchbay can't tell. KEYS: host_keys.read's
    answer, when the caller has it."""
    from . import settings_store

    folder_path = configs_dir or config_backup.CONFIGS_DIR
    if not config_backup.reads_repo(settings, folder_path):
        return None
    try:
        if keys is None:
            keys = host_keys.read(settings, folder_path, conn)
        if keys is None:
            return None
        folder = os.open(folder_path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            runs = config_repo._status(folder)
        finally:
            os.close(folder)
        stored = settings_store.read(conn)
    except (OSError, sqlite3.Error, settings_store.DeclarationReadError):
        return None
    logins = {e["device"]: e["login"] for e in stored.doc.get("device_logins", ())}
    enables = _enables(conn, stored.login_secrets, env)
    written = config_backup.list_written(folder_path)
    ended = max((r.end for r in runs.values() if r.end is not None), default=None)
    out = {}
    for d in keys.devices:
        login = logins.get(d.name, "")
        out[d.name] = one(d.name, runs.get(d.name), d, login, enables.get(login), written, now,
                          _links(stored.doc, d.name, login), ended)
    if sum(s.state in (FIRST, AGAIN) for s in out.values()) > 1:
        out = {n: replace(s, why=SHARED) if s.why is SLOW else s for n, s in out.items()}
    return out


def warnings(states: Mapping[str, State] | None) -> list[str]:
    """The poll's lines: each device whose login or model someone has to
    fix. host_keys.warnings names the ones that its SSH host key, or a model
    that the engine lacks, holds back."""
    return [f"{s.name}: {s.why.short}. {s.why.more}".rstrip()
            for s in (states or {}).values()
            if s.state == FAILED and s.why and s.why.kind in ("login", "enable", "model")]
