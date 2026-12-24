"""The monitoring engine's setup (#350, images/monitor/setup.sh): the
service account, its API token, the discovery interval, and the link file
that patchbay reads, against a fake engine (tests/fake_engine.py)."""

import contextlib
import fcntl
import json
import os
import select
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SETUP = ROOT / "images" / "monitor" / "setup.sh"
ENTRY = ROOT / "images" / "monitor" / "entrypoint.sh"
FAKE = Path(__file__).with_name("fake_engine.py")
MARK = "made by the patchbay stack"
FIELDS = ["format", "role", "engine", "address", "account", "token_id", "token", "created"]


class Engine:
    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.state = tmp / "state.json"
        self.link_dir = tmp / "link"
        self.link_dir.mkdir()
        self.link = self.link_dir / "monitor.json"
        bin_dir = tmp / "bin"
        bin_dir.mkdir()
        self.requests = tmp / "requests"
        self.requests.mkdir()
        self.mounts = tmp / "mountinfo"
        self.mount_requests("rw,nosuid")
        self.halted = tmp / "halted"
        halt = tmp / "halt"
        halt.write_text(f'#!/bin/sh\necho halt >> "{self.halted}"\n')
        halt.chmod(0o755)
        for name in ("lnms", "mariadb", "curl", "chown", "stat", "flock", "php"):
            f = bin_dir / name
            f.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE}" {name} "$@"\n')
            f.chmod(0o755)
        # gosu runs the rest as the user it names: here, as the test's user
        gosu = bin_dir / "gosu"
        gosu.write_text('#!/bin/sh\nRUN_AS=$1; export RUN_AS; shift\nexec "$@"\n')
        gosu.chmod(0o755)
        self.pw = tmp / "pw"
        self.pw.write_text("db-pw-0123")
        self.pw.chmod(0o600)
        self.save({"users": [], "tokens": [], "config": {}, "next": 0, "api": "up",
                   "owners": {}, "calls": [], "db_password": "db-pw-0123"})
        text = SETUP.read_text()
        for old, new in [("link_dir=/run/patchbay/link\n", f"link_dir={self.link_dir}\n"),
                         ("wait_s=5 ", "wait_s=0.1 "),
                         ("api_wait_s=1800 ", "api_wait_s=2 "),
                         ("discovery_wait_s=900 ", "discovery_wait_s=4 "),
                         ("requests_dir=/run/patchbay/requests ", f"requests_dir={self.requests} "),
                         ("mounts=/proc/self/mountinfo ", f"mounts={self.mounts} "),
                         ("serve_s=10 ", "serve_s=0.1 "),
                         ("requester=10001 ", f"requester={os.getuid()} "),
                         ("db_wait_s=120 ", "db_wait_s=1 "),
                         ("rotate_wait_s=180 ", "rotate_wait_s=8 "),
                         ("watch_s=15 ", "watch_s=0.1 "),
                         ("halt=/run/s6/basedir/bin/halt ", f"halt={halt} "),
                         ("config_cache=/opt/librenms/bootstrap/cache/config.php ",
                          f"config_cache={tmp / 'config.php'} ")]:
            assert old in text, old
            text = text.replace(old, new)
        self.script = tmp / "setup.sh"
        self.script.write_text(text)
        self.env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}",
                    "FAKE_ENGINE": str(self.state), "DB_HOST": "monitor-db",
                    "DB_PASSWORD_FILE": str(tmp / "pw")}

    def mount_requests(self, options):
        """The container's mount table, with the requests volume mounted with
        OPTIONS, or without it for None."""
        rows = ["1 0 0:1 / / rw - overlay overlay rw",
                f"2 1 8:1 /v/link/_data {self.link_dir} rw - ext4 /dev/sda1 rw"]
        if options:
            rows.append(f"3 1 8:1 /v/requests/_data {self.requests} {options} - ext4 /dev/sda1 rw")
        self.mounts.write_text("\n".join(rows) + "\n")

    def load(self):
        return json.loads(self.state.read_text())

    def save(self, s):
        tmp = self.state.with_name("state.json.test")
        tmp.write_text(json.dumps(s))
        os.replace(tmp, self.state)       # the fake reads it while the test saves

    def edit(self, **kw):
        s = self.load()
        s.update(kw)
        self.save(s)

    def run(self, what="setup", timeout=30):
        s = self.load()
        s["calls"] = []
        self.save(s)
        # as the startup script runs it
        args = [what, "--at-start"] if what == "rotate-db" else [what]
        p = subprocess.run(["sh", str(self.script), *args], env=self.env, text=True,
                           capture_output=True, timeout=timeout)
        return p.returncode, p.stdout + p.stderr

    def lnms_calls(self):
        return [c[1:] for c in self.load()["calls"] if c[0] == "lnms"]

    def fields(self):
        return json.loads(self.link.read_text())


@pytest.fixture
def engine(tmp_path):
    return Engine(tmp_path)


def secrets(e):
    return [t["secret"] for t in e.load()["tokens"]]


def test_a_first_start_sets_everything_up(engine):
    rc, out = engine.run()
    assert rc == 0, out
    s = engine.load()
    [user] = s["users"]
    assert (user["username"], user["descr"], user["role"]) == ("patchbay", MARK, "admin")
    # the password can't verify, and the new password skipped the breach check
    assert user["password"] is None and user["breach_checked"] is False
    # the engine had no value for the breach check: it has none again
    assert s["config"] == {"service_discovery_frequency": "3600"}
    [token] = s["tokens"]
    f = engine.fields()
    assert list(f) == FIELDS
    assert f["format"] == 1 and f["role"] == "monitor" and f["engine"] == "librenms"
    assert f["address"] == "http://monitor:8000" and f["account"] == "patchbay"
    assert f["token"] == f"{token['id']}|{token['secret']}" and f["token_id"] == token["id"]
    assert engine.link.stat().st_mode & 0o777 == 0o400
    assert s["owners"][str(engine.link.stat().st_ino)] == "10001 10001"
    assert ["chown", "0:10001", "link"] in s["calls"]
    assert engine.link_dir.stat().st_mode & 0o777 == 0o750
    assert list(engine.link_dir.iterdir()) == [engine.link]
    # neither the token nor the account's password reaches the log
    assert token["secret"] not in out and user["given_password"] not in out
    assert "made the service account patchbay" in out
    assert "set the discovery interval to one hour" in out


def test_a_later_start_changes_nothing_while_the_token_works(engine):
    engine.run()
    before = (engine.link.read_text(), engine.link.stat().st_ino)
    rc, out = engine.run()
    assert rc == 0
    assert engine.lnms_calls() == []
    assert (engine.link.read_text(), engine.link.stat().st_ino) == before
    assert "the API token works" in out and secrets(engine)[0] not in out


def test_a_refused_token_is_replaced_and_revoked(engine):
    engine.run()
    old = engine.fields()["token_id"]
    engine.edit(tokens=[])          # someone revoked it in the engine's UI
    rc, out = engine.run()
    assert rc == 0, out
    new = engine.fields()
    assert new["token_id"] != old
    assert [t["id"] for t in engine.load()["tokens"]] == [new["token_id"]]
    assert "refuses the saved token" in out
    assert not any(sec in out for sec in secrets(engine))


def test_a_new_token_revokes_the_accounts_others_and_no_other_accounts(engine):
    engine.edit(users=[{"user_id": 1, "username": "admin", "descr": "", "role": "admin"},
                       {"user_id": 2, "username": "patchbay", "descr": MARK, "role": "admin"}],
                tokens=[{"id": 1, "uid": 1, "secret": "Adminsecret"},
                        {"id": 2, "uid": 2, "secret": "Orphansecret"}], next=2)
    rc, out = engine.run()     # a link volume lost, or a write that a stop cut off
    assert rc == 0, out
    tokens = {t["id"]: t["uid"] for t in engine.load()["tokens"]}
    assert tokens == {1: 1, 3: 2}
    assert ["api:token-revoke", "patchbay", "2"] in engine.lnms_calls()
    assert not any(c[0] == "user:add" for c in engine.lnms_calls())


def test_a_moved_install_gets_the_account_beside_its_own(engine):
    users = [{"user_id": 1, "username": "admin", "descr": "", "role": "admin"},
             {"user_id": 4, "username": "reader", "descr": "", "role": "global-read"}]
    tokens = [{"id": 7, "uid": 1, "secret": "Oldtoken"}]
    engine.edit(users=users, tokens=tokens, next=7,
                config={"service_discovery_frequency": "7200"})
    rc, out = engine.run()
    assert rc == 0, out
    s = engine.load()
    assert s["users"][:2] == users and s["users"][2]["username"] == "patchbay"
    assert s["tokens"][0] == tokens[0] and len(s["tokens"]) == 2
    assert s["config"] == {"service_discovery_frequency": "7200"}   # the operator's value stays
    assert not any(c[0] == "config:set" and "service_discovery_frequency" in c
                   for c in engine.lnms_calls())


def test_someone_elses_patchbay_account_is_left_alone(engine):
    engine.edit(users=[{"user_id": 3, "username": "patchbay", "descr": "mine", "role": "user"}])
    rc, out = engine.run()
    assert rc == 1
    assert engine.load()["users"] == [{"user_id": 3, "username": "patchbay", "descr": "mine",
                                       "role": "user"}]
    assert engine.load()["tokens"] == [] and not engine.link.exists()
    assert "exists that the stack didn't make" in out
    assert "lnms api:token-create patchbay-manual" in out     # the fallback


def test_an_unchecked_token_is_kept(engine):
    engine.run()
    before = engine.link.read_text()
    engine.edit(api="error")
    rc, out = engine.run()
    assert rc == 0
    assert engine.link.read_text() == before and engine.lnms_calls() == []
    assert "couldn't check the saved token (HTTP 500)" in out


def test_an_engine_that_never_answers_gets_nothing_written(engine):
    engine.edit(api="down")
    rc, out = engine.run()
    assert rc == 1
    assert engine.lnms_calls() == [] and not engine.link.exists()
    assert "didn't answer" in out and "by hand" in out


def test_a_failed_token_command_logs_no_token_shaped_line(engine):
    engine.edit(fail="api:token-create")
    rc, out = engine.run()
    assert rc == 1 and not engine.link.exists()
    assert "Leakedsecret" not in out
    assert "couldn't make an API token" in out


def test_output_without_a_token_writes_nothing_and_revokes_what_it_made(engine):
    engine.edit(garbled=True)
    rc, out = engine.run()
    assert rc == 1 and not engine.link.exists()
    assert "printed no API token" in out
    assert engine.load()["tokens"] == []      # no live token left behind


@pytest.mark.parametrize("users", [
    # a directory account with the name: LibreNMS's token commands find it first
    [{"user_id": 3, "username": "patchbay", "auth_type": "ldap", "descr": ""}],
    # the stack's account and a directory one of the same name
    [{"user_id": 3, "username": "patchbay", "auth_type": "ldap", "descr": ""},
     {"user_id": 5, "username": "patchbay", "auth_type": "mysql", "descr": MARK}],
    # the mark alone doesn't make a directory account the stack's
    [{"user_id": 3, "username": "patchbay", "auth_type": "ldap", "descr": MARK}],
])
def test_another_account_with_the_name_gets_no_token(engine, users):
    engine.edit(users=users)
    rc, out = engine.run()
    assert rc == 1
    s = engine.load()
    assert s["users"] == users and s["tokens"] == [] and not engine.link.exists()
    assert not any(c[0] in ("user:add", "api:token-create") for c in engine.lnms_calls())
    assert "exists that the stack didn't make" in out


def test_an_unreadable_database_changes_nothing(engine):
    engine.edit(db="down")
    rc, out = engine.run()
    assert rc == 1
    assert engine.lnms_calls() == [] and not engine.link.exists()
    assert "couldn't read the engine's database" in out
    assert "exists that the stack didn't make" not in out


def test_an_old_file_layout_is_rewritten_with_the_same_token(engine):
    engine.run()
    f = engine.fields()
    engine.link.chmod(0o600)
    engine.link.write_text(json.dumps({"format": 1, "token": f["token"]}))
    rc, out = engine.run()
    assert rc == 0, out
    assert engine.fields()["token"] == f["token"] and list(engine.fields()) == FIELDS
    assert engine.link.stat().st_mode & 0o777 == 0o400
    assert not any(c[0] == "api:token-create" for c in engine.lnms_calls())


def test_a_cut_off_write_is_removed(engine):
    engine.run()
    left = engine.link_dir / ".monitor.json.123"
    left.write_text("partial")
    engine.run()
    assert not left.exists()


def test_no_link_volume_means_nothing_to_do(engine):
    engine.link_dir.rmdir()
    rc, out = engine.run()
    assert rc == 0 and "nothing to set up" in out
    assert engine.load()["calls"] == []


def test_a_second_setup_waits_for_none(engine):
    engine.edit(locked=True)
    rc, out = engine.run()
    assert rc == 0 and "another setup is running" in out
    assert engine.lnms_calls() == []


def test_the_dispatcher_waits_for_the_discovery_interval(engine):
    p = subprocess.Popen(["sh", str(engine.script), "wait"], env=engine.env, text=True,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    # until it has looked once and found no value
    end = time.time() + 10
    while not any(c[0] == "sql" and "service_discovery_frequency" in c[1]
                  for c in engine.load()["calls"]):
        assert time.time() < end and p.poll() is None
        time.sleep(0.05)
    time.sleep(0.2)
    assert p.poll() is None, "the dispatcher must wait"
    engine.edit(config={"service_discovery_frequency": "3600"})
    out, _ = p.communicate(timeout=10)
    assert p.returncode == 0
    assert "waiting for the monitoring engine to set its discovery interval" in out


def test_a_stop_before_the_first_sleep_signals_no_other_process(engine):
    """The trap kills the sleeper only when there is one (#405): with none,
    `kill 0` would signal the whole process group."""
    sentinel = engine.tmp / "sentinel"
    # a slow first look at the database, so the stop lands before any sleeper
    slow = engine.tmp / "slow"
    slow.mkdir()
    (slow / "mariadb").write_text(f'#!/bin/sh\ntouch "{engine.tmp}/looking"\nsleep 1\nexec "{engine.tmp}/bin/mariadb" "$@"\n')
    (slow / "mariadb").chmod(0o755)
    env = {**engine.env, "PATH": f"{slow}:{engine.env['PATH']}"}
    # one process group: a bystander, then the dispatcher's wait
    p = subprocess.Popen(
        ["sh", "-c", f'sleep 120 > /dev/null 2>&1 & echo $! > "{sentinel}"; exec sh "{engine.script}" wait'],
        env=env, text=True, start_new_session=True,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        end = time.time() + 60
        while not (engine.tmp / "looking").exists():
            assert time.time() < end and p.poll() is None
            time.sleep(0.01)
        p.send_signal(signal.SIGTERM)   # the script is in its first look, before any sleeper
        out, _ = p.communicate(timeout=60)
        assert p.returncode == 0, out
        bystander = int(sentinel.read_text())
        os.kill(bystander, 0)       # still there
    finally:
        if sentinel.exists():
            try:
                os.kill(int(sentinel.read_text()), signal.SIGKILL)
            except OSError:
                pass


def test_the_dispatcher_doesnt_wait_without_the_link_volume(engine):
    engine.link_dir.rmdir()
    rc, out = engine.run("wait")
    assert rc == 0 and out == ""


def test_the_dispatcher_starts_anyway_after_its_wait(engine):
    rc, out = engine.run("wait")
    assert rc == 0 and "starting with the engine's default" in out


def test_a_set_interval_means_no_wait(engine):
    engine.edit(config={"service_discovery_frequency": "21600"})
    rc, out = engine.run("wait")
    assert rc == 0 and out == ""


@pytest.mark.parametrize("env,expect", [
    ({}, ["rotate-db", "start"]), ({"SIDECAR_DISPATCHER": "1"}, ["wait", "watch"]),
    ({"SIDECAR_SYSLOGNG": "1"}, []), ({"SIDECAR_SNMPTRAPD": "1"}, [])])
def test_the_startup_script_runs_each_role_then_hands_over(tmp_path, env, expect):
    calls = tmp_path / "calls"
    setup = tmp_path / "setup"
    setup.write_text(f'#!/bin/sh\necho "$1" >> {calls}\n')
    init = tmp_path / "init"
    init.write_text(f'#!/bin/sh\nsleep 0.3; echo "init $*" >> {calls}\n')
    for f in (setup, init):
        f.chmod(0o755)
    text = ENTRY.read_text()
    assert text.count("/usr/local/bin/patchbay-setup") == 4 and 'exec /init "$@"' in text
    script = tmp_path / "entrypoint.sh"
    script.write_text(text.replace("/usr/local/bin/patchbay-setup", str(setup))
                      .replace('exec /init "$@"', f'exec {init} "$@"'))
    clean = {k: v for k, v in os.environ.items() if not k.startswith("SIDECAR_")}
    subprocess.run(["sh", str(script), "a", "b"], env={**clean, **env}, check=True, timeout=10)
    lines = calls.read_text().split("\n")[:-1]
    # each role's first step ends before upstream starts; the second runs beside it
    assert lines == expect + ["init a b"]


@pytest.mark.parametrize("env", [{"SIDECAR_DISPATCHER": "1"}, {}])
def test_a_stop_before_upstream_starts_stops_at_once(tmp_path, env):
    """The dispatcher's wait, and the engine's database password change."""
    calls = tmp_path / "calls"
    setup = tmp_path / "setup"
    setup.write_text("#!/bin/sh\nexec sleep 30\n")
    init = tmp_path / "init"
    init.write_text(f"#!/bin/sh\necho init >> {calls}\n")
    for f in (setup, init):
        f.chmod(0o755)
    script = tmp_path / "entrypoint.sh"
    script.write_text(ENTRY.read_text().replace("/usr/local/bin/patchbay-setup", str(setup))
                      .replace('exec /init "$@"', f'exec {init} "$@"'))
    clean = {k: v for k, v in os.environ.items() if not k.startswith("SIDECAR_")}
    p = subprocess.Popen(["sh", str(script)], env={**clean, **env})
    time.sleep(0.5)
    p.terminate()
    assert p.wait(timeout=5) == 143
    assert not calls.exists(), "upstream must not start after a stop"


# --- the service account's password (#399) -----------------------------------

BREACH = "password.uncompromised"


def breach_calls(engine):
    return [c for c in engine.lnms_calls() if c[0] == "config:set" and BREACH in c]


@pytest.mark.parametrize("prior", ["true", "false"])
def test_the_breach_setting_has_its_earlier_value_after_a_setup(engine, prior):
    s = engine.load()
    s["config"][BREACH] = prior
    engine.save(s)
    rc, out = engine.run()
    assert rc == 0, out
    s = engine.load()
    assert s["config"][BREACH] == prior
    [user] = s["users"]
    assert user["breach_checked"] is False           # off for the one user:add
    assert [c[-1] for c in breach_calls(engine)] == ["false", prior]
    names = [c[0] for c in engine.lnms_calls()]
    assert names.index("user:add") > names.index("config:set")


@pytest.mark.parametrize("prior", [None, "true", "false"])
def test_the_breach_setting_has_its_earlier_value_after_a_failed_user_add(engine, prior):
    s = engine.load()
    s["fail"] = "user:add"
    if prior:
        s["config"][BREACH] = prior
    engine.save(s)
    rc, out = engine.run()
    assert rc == 1
    s = engine.load()
    assert s["config"].get(BREACH) == prior
    assert s["users"] == [] and "couldn't make the service account" in out


def test_a_stop_during_user_add_restores_the_breach_setting(engine):
    s = engine.load()
    s["slow"] = "user:add"
    s["config"][BREACH] = "true"
    engine.save(s)
    p = subprocess.Popen(["sh", str(engine.script), "setup"], env=engine.env, text=True,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    end = time.time() + 20
    while engine.load()["config"].get(BREACH) != "false":
        assert time.time() < end and p.poll() is None
        time.sleep(0.05)
    p.terminate()
    p.communicate(timeout=20)
    assert engine.load()["config"][BREACH] == "true"


def test_no_setting_is_left_when_a_stop_cuts_off_an_unset_value(engine):
    engine.edit(slow="user:add")
    p = subprocess.Popen(["sh", str(engine.script), "setup"], env=engine.env, text=True,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    end = time.time() + 20
    while engine.load()["config"].get(BREACH) != "false":
        assert time.time() < end and p.poll() is None
        time.sleep(0.05)
    p.terminate()
    p.communicate(timeout=20)
    assert BREACH not in engine.load()["config"]


def test_an_unwritable_breach_setting_makes_no_account(engine):
    engine.edit(fail_config=BREACH)
    rc, out = engine.run()
    assert rc == 1
    s = engine.load()
    assert s["users"] == [] and BREACH not in s["config"]
    assert "couldn't turn off the engine's breach check" in out


def test_an_unreadable_database_leaves_the_breach_setting_alone(engine):
    engine.edit(db="down")
    rc, _ = engine.run()
    assert rc == 1 and breach_calls(engine) == []


def test_a_later_start_leaves_the_breach_setting_and_the_password_alone(engine):
    engine.run()
    s = engine.load()
    s["config"][BREACH] = "true"
    engine.save(s)
    rc, out = engine.run()
    assert rc == 0, out
    assert breach_calls(engine) == [] and engine.load()["config"][BREACH] == "true"
    assert not any(c[0] == "sql" and c[1].startswith(("update", "delete")) for c in engine.load()["calls"])


def test_the_lock_touches_the_stacks_own_row_only(engine):
    users = [{"user_id": 1, "username": "admin", "descr": "", "role": "admin", "password": "hash"}]
    engine.edit(users=users)
    rc, out = engine.run()
    assert rc == 0, out
    s = engine.load()
    assert s["users"][0]["password"] == "hash"            # another account's hash stays
    assert s["users"][1]["username"] == "patchbay" and s["users"][1]["password"] is None
    [update] = [c[1] for c in s["calls"] if c[0] == "sql" and c[1].startswith("update")]
    assert update == ("update users set password = null where user_id = 2 and username = 'patchbay' "
                      "and auth_type = 'mysql' and descr = 'made by the patchbay stack'")


def test_the_link_folder_is_set_again_when_a_first_mount_left_another_owner(engine):
    """#438: Podman gives a new volume the owner of the first mount point it
    copies; the setup puts the folder right at each check and says so."""
    engine.run()
    s = engine.load()
    s["owners"][str(engine.link_dir.stat().st_ino)] = "0 0"   # as a first mount left it
    engine.save(s)
    rc, out = engine.run()
    assert rc == 0, out
    assert "set the owner and mode of" in out and "(it was: 0 0 750)" in out
    assert ["chown", "0:10001", "link"] in engine.load()["calls"]
    # right already: no second message
    rc, out = engine.run()
    assert "set the owner and mode of" not in out


def requests_folder(engine, owner, mode):
    engine.edit(owners={**engine.load()["owners"], str(engine.requests.stat().st_ino): owner})
    engine.requests.chmod(mode)


def start_until(engine, *texts, seconds=20):
    """`start` in the background, as the startup script runs it, until its log
    has each of TEXTS; its whole log. Nothing of that start runs on when this
    returns (#701): the script goes on after the line, in a `setup` child that
    a stop of the start's shell alone leaves running, and what that child
    saved then undid the test's own change of the state."""
    engine.edit(calls=[])
    log = engine.tmp / "start.log"
    # a pipe that everything the start runs holds open: it ends when they have all exited
    ended, w = os.pipe()
    held = fcntl.fcntl(w, fcntl.F_DUPFD, 100)       # above the script's own, 9
    os.close(w)
    with log.open("w") as f:
        p = subprocess.Popen(["sh", str(engine.script), "start"], env=engine.env,
                             stdout=f, stderr=subprocess.STDOUT, pass_fds=[held],
                             start_new_session=True)
    os.close(held)
    try:
        end = time.time() + seconds
        while not all(t in log.read_text() for t in texts):
            assert time.time() < end and p.poll() is None, log.read_text()
            time.sleep(0.05)
    finally:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(p.pid, signal.SIGTERM)
        p.wait(timeout=20)
        gone = select.select([ended], [], [], 20)[0]
        os.close(ended)
        assert gone, "the start left a process running"
    return log.read_text()


def test_nothing_of_a_start_runs_on_after_it_is_stopped(engine):
    """#701: the revocation of the earlier token comes after the log line that
    a test waits for, and here it takes a while."""
    engine.run()
    engine.edit(tokens=[{**engine.load()["tokens"][0], "secret": "refused"}],
                slow="api:token-revoke")
    start_until(engine, "made an API token")
    left = engine.load()
    time.sleep(4)       # longer than the fake's revocation takes
    assert engine.load() == left


@pytest.mark.parametrize("owner,mode", [("0 0", 0o700), ("0 0", 0o755), ("10001 10001", 0o755),
                                        ("10001 10001", 0o2700)])
def test_a_start_gives_the_requests_folder_back_to_patchbay(engine, owner, mode):
    """#671: Podman 5 gives an empty volume to root when an image without the
    folder mounts it. The next start of the engine puts it right, first of
    all, and touches nothing that patchbay put in it."""
    me = os.getuid()
    owner = owner.replace("10001", str(me))
    outside = engine.tmp / "outside"
    outside.mkdir(mode=0o755)
    (engine.requests / "planted").symlink_to(outside)
    (engine.requests / "file").write_text("x")
    (engine.requests / "file").chmod(0o644)
    requests_folder(engine, owner, mode)
    out = start_until(engine, "made an API token")
    first = f"set the owner and mode of {engine.requests} to {me}:{me}, 0700 (it was: {owner} {mode:o})"
    assert out.splitlines()[0] == f"patchbay-setup: {first}"
    assert engine.requests.stat().st_mode & 0o7777 == 0o700
    s = engine.load()
    assert s["owners"][str(engine.requests.stat().st_ino)] == f"{me} {me}"
    assert [c for c in s["calls"] if c[0] == "chown" and c[2] not in ("link",)
            and not c[2].startswith(".monitor")] == [["chown", f"{me}:{me}", "requests"]]
    assert outside.stat().st_mode & 0o777 == 0o755
    assert (engine.requests / "file").stat().st_mode & 0o777 == 0o644
    # right already: the next start says and changes nothing
    out = start_until(engine, "nothing to change")
    assert str(engine.requests) not in out
    assert ["chown", f"{me}:{me}", "requests"] not in engine.load()["calls"]


def test_a_read_only_requests_volume_is_left_alone(engine):
    """A stack file of revision 1 mounts it read-only in the engine."""
    engine.mount_requests("ro,nosuid")
    requests_folder(engine, "0 0", 0o755)
    out = start_until(engine, "made an API token")
    assert "isn't patchbay's alone (it is: 0 0 755), and this container mounts it read-only" in out
    assert engine.requests.stat().st_mode & 0o777 == 0o755
    assert not [c for c in engine.load()["calls"] if c[0] == "chown" and c[2] == "requests"]


def test_the_requests_folder_of_the_image_alone_is_no_volume(engine):
    """The image has the folder (#671), so only a mount counts as the volume."""
    engine.mount_requests(None)
    requests_folder(engine, "0 0", 0o755)
    out = start_until(engine, "no requests volume")
    assert "rotation from Ops is off" in out and "set the owner and mode of " + str(engine.requests) not in out
    assert engine.requests.stat().st_mode & 0o777 == 0o755


def test_a_link_in_the_requests_folders_place_is_not_followed(engine):
    outside = engine.tmp / "outside"
    outside.mkdir()
    outside.chmod(0o755)
    engine.requests.rmdir()
    engine.requests.symlink_to(outside)
    out = start_until(engine, "made an API token")
    assert str(engine.requests) not in out
    assert outside.stat().st_mode & 0o777 == 0o755


def test_a_requests_folder_that_cant_be_changed_doesnt_stop_the_start(engine):
    requests_folder(engine, "0 0", 0o700)
    engine.edit(chown_fails=True)
    out = start_until(engine, "couldn't set the owner and mode of " + str(engine.link_dir))
    assert f"couldn't set the owner and mode of {engine.requests} (it is: 0 0 700)" in out


def test_the_manual_fallback_names_podman_under_podman(engine):
    engine.edit(api="down")
    engine.env["container"] = "podman"
    rc, out = engine.run()
    assert rc != 0
    assert "podman exec patchbay-monitor sh -c" in out and "docker compose" not in out
