"""The engine images' startup scripts (#336): the config backup script holds
the engine back until the device list is usable, and hands over to upstream's
entrypoint with the original command. The monitor script starts the setup of
#350 (tests/test_engine_setup.py) and hands over to upstream's /init."""

import os
import re
import signal
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
BACKUP = ROOT / "images" / "config-backup" / "entrypoint.sh"
MONITOR = ROOT / "images" / "monitor" / "entrypoint.sh"


@pytest.fixture
def engine(tmp_path):
    """A fake `dumb-init` first on PATH, and a copy of the script that points
    at a scratch directory and checks every second (the paths and the interval
    are constants in the image)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "dumb-init"
    fake.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$ENGINE_ARGS"\n')
    fake.chmod(0o755)
    conf = tmp_path / "conf"
    conf.mkdir()
    script, lib = tmp_path / "entrypoint.sh", tmp_path / "devices.sh"
    text, shared = BACKUP.read_text(), (BACKUP.parent / "devices.sh").read_text()
    # the paths live in devices.sh (#356), which the image puts in /usr/local/lib
    assert "dir=/home/oxidized/.config/oxidized\n" in shared and "wait_s=10\n" in text
    assert ". /usr/local/lib/patchbay/devices.sh\n" in text
    lib.write_text(shared.replace("dir=/home/oxidized/.config/oxidized\n", f"dir={conf}\n"))
    script.write_text(text.replace(". /usr/local/lib/patchbay/devices.sh\n", f". {lib}\n")
                      .replace("wait_s=10\n", "wait_s=1\n"))
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}",
           "ENGINE_ARGS": str(tmp_path / "args")}
    return env, tmp_path / "args", script, conf


def start(env, script):
    return subprocess.Popen(
        ["sh", str(script), "runsvdir", "-P", "/etc/service"], env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


CSV = "source:\n  default: csv\n  csv:\n    file: router.db\n"


def test_starts_the_engine_when_a_device_line_exists(engine):
    env, args, script, conf = engine
    (conf / "config").write_text(CSV)
    (conf / "router.db").write_text("# header\n\nsw1.example.net:192.0.2.1:ios\n")
    out, _ = start(env, script).communicate(timeout=10)
    assert args.read_text().split() == ["--", "runsvdir", "-P", "/etc/service"]
    assert "starting Oxidized" in out


def test_makes_the_folder_writable_by_the_engines_group_at_each_start(engine, tmp_path):
    # whichever container made the volume (#356): chown as root, then chmod as
    # the folder's owner, because the container has no CAP_FOWNER
    env, args, script, conf = engine
    calls = tmp_path / "calls"
    for tool in ("chown", "chpst"):
        fake = tmp_path / "bin" / tool
        fake.write_text(f'#!/bin/sh\necho "{tool} $*" >> "{calls}"\n')
        fake.chmod(0o755)
    (conf / "config").write_text(CSV)
    (conf / "router.db").write_text("sw1.example.net:192.0.2.1:ios\n")
    out, _ = start(env, script).communicate(timeout=10)
    assert calls.read_text().splitlines() == [
        f"chown oxidized:oxidized {conf}", f"chpst -u oxidized:oxidized chmod 2770 {conf}",
        # the hook's folder, readable by the group, which patchbay is in (#357)
        f"chpst -u oxidized:oxidized mkdir -m 2750 {conf}/status"]
    assert "writable by the engine's group" in out and "starting Oxidized" in out


def test_makes_the_history_readable_by_the_engines_group_at_each_start(engine, tmp_path):
    """#357: patchbay reads the repository and the hook's files as the group."""
    env, args, script, conf = engine
    calls = tmp_path / "calls"
    for tool in ("chown", "chpst"):
        fake = tmp_path / "bin" / tool
        fake.write_text(f'#!/bin/sh\necho "{tool} $*" >> "{calls}"\n')
        fake.chmod(0o755)
    (conf / "config").write_text(CSV)
    (conf / "router.db").write_text("sw1.example.net:192.0.2.1:ios\n")
    (conf / "repo").mkdir()
    (conf / "status").mkdir()
    out, _ = start(env, script).communicate(timeout=10)
    lines = calls.read_text().splitlines()
    assert f"chpst -u oxidized:oxidized chmod -R g+rX {conf}/repo" in lines
    assert f"chpst -u oxidized:oxidized chmod -R g+rX {conf}/status" in lines
    assert not any("mkdir" in ln for ln in lines)         # status/ was there
    assert "starting Oxidized" in out


def test_starts_even_when_the_folder_cant_be_made_writable(engine, tmp_path):
    env, args, script, conf = engine
    fake = tmp_path / "bin" / "chown"
    fake.write_text("#!/bin/sh\nexit 1\n")
    fake.chmod(0o755)
    (conf / "config").write_text(CSV)
    (conf / "router.db").write_text("sw1.example.net:192.0.2.1:ios\n")
    out, _ = start(env, script).communicate(timeout=10)
    assert "couldn't make" in out and "starting Oxidized" in out


@pytest.mark.parametrize("with_config", [True, False])
@pytest.mark.parametrize("content", [None, "", "\n   \n", "# only a comment\n  # another\n"])
def test_waits_while_the_list_is_missing_or_empty_then_starts(engine, content, with_config):
    env, args, script, conf = engine
    if with_config:   # no config at all is a new install: gated too
        (conf / "config").write_text(CSV)
    router = conf / "router.db"
    if content is not None:
        router.write_text(content)
    p = start(env, script)
    time.sleep(2.5)
    assert p.poll() is None, "the script must wait, not exit"
    assert not args.exists(), "the engine must not start without a device"
    router.write_text("sw1.example.net:192.0.2.1:ios\n")
    out, _ = p.communicate(timeout=10)
    assert p.returncode == 0
    assert args.exists()
    assert "waiting for a device list" in out
    assert str(router) in out


@pytest.mark.parametrize("source", ["http", "sql"])
def test_another_source_starts_the_engine_without_waiting(engine, source):
    env, args, script, conf = engine
    (conf / "config").write_text(f"source:\n  default: {source}\n")
    out, _ = start(env, script).communicate(timeout=5)
    assert args.read_text().split() == ["--", "runsvdir", "-P", "/etc/service"]
    assert "waiting" not in out


def test_names_an_unreadable_list(engine):
    env, args, script, conf = engine
    if os.getuid() == 0:
        pytest.skip("root reads everything")
    router = conf / "router.db"
    router.write_text("sw1.example.net:192.0.2.1:ios\n")
    router.chmod(0)
    p = start(env, script)
    time.sleep(1.5)
    router.chmod(0o600)
    out, _ = p.communicate(timeout=10)
    assert "is not readable" in out


def test_names_a_directory_at_the_list_path(engine):
    env, args, script, conf = engine
    (conf / "router.db").mkdir()
    p = start(env, script)
    time.sleep(1.5)
    p.send_signal(signal.SIGTERM)
    out, _ = p.communicate(timeout=5)
    assert "is a directory" in out


def test_a_stop_signal_ends_the_wait_quickly(engine):
    env, args, script, conf = engine
    p = start(env, script)
    time.sleep(1)
    p.send_signal(signal.SIGTERM)
    out, _ = p.communicate(timeout=5)
    assert p.returncode == 0
    assert not args.exists()


def _gnu_stat() -> bool:
    return subprocess.run(["stat", "-c", "%u", "/"], capture_output=True).returncode == 0


def _patchbays_list(conf):
    """patchbay's config, which has Oxidized read the engine's copy of the
    list (#425), and patchbay's list, with one device."""
    from patchbay import config_backup as cb
    (conf / "config").write_text(cb.CONFIG_TEXT.replace(cb.ENGINE_DIR, str(conf)))
    (conf / "router.db").write_text(cb.LIST_HEAD + "sw1\t192.0.2.10\tios\tu\tp\tnil\n")


def test_the_wait_names_why_the_host_key_service_refused_to_run(engine, tmp_path):
    """A pass that refuses hostkeys/ stops the engine for good: the waiting
    line says so, and doesn't blame the devices."""
    env, args, script, conf = engine
    _patchbays_list(conf)
    service = tmp_path / "hostkeys.rb"
    service.write_text("# a stand-in\n")
    script.write_text(script.read_text().replace("hostkeys=/etc/service/patchbay-hostkeys/run\n",
                                                 f"hostkeys={service}\n"))
    fake = tmp_path / "bin" / "ruby"
    fake.write_text(f'#!/bin/sh\necho "patchbay-config-backup: host keys: {conf}/hostkeys isn\'t '
                    'the engine\'s user\'s"\n')
    fake.chmod(0o755)
    p = start(env, script)
    time.sleep(1.5)
    p.send_signal(signal.SIGTERM)
    out, _ = p.communicate(timeout=5)
    assert (f"waiting: the engine can't record SSH host keys, so Oxidized has no device list: "
            f"{conf}/hostkeys isn't the engine's user's") in out
    assert "whose SSH host key the engine has recorded" not in out and not args.exists()
    # and with nothing refused, the line names the devices, as before
    fake.write_text("#!/bin/sh\necho 'patchbay-config-backup: recorded nothing'\n")
    p = start(env, script)
    time.sleep(1.5)
    p.send_signal(signal.SIGTERM)
    out, _ = p.communicate(timeout=5)
    assert "recorded nothing" in out and "whose SSH host key the engine has recorded" in out


@pytest.mark.skipif(not _gnu_stat(), reason="needs GNU stat, as the image has")
def test_gives_hostkeys_back_to_the_engines_user_without_following_a_link(engine, tmp_path):
    """After a restore with other owners, hostkeys.rb refuses hostkeys/ on
    every pass. As root, before the wait, the script gives the folder and
    the names directly in it back, with chown -h from inside the folder: a
    link there changes itself, a folder there isn't entered, and a link in
    the folder's place is left alone."""
    env, args, script, conf = engine
    calls = tmp_path / "calls"
    (tmp_path / "bin" / "chown").write_text(f'#!/bin/sh\necho "$PWD|$*" >> "{calls}"\n')
    (tmp_path / "bin" / "id").write_text(
        '#!/bin/sh\n[ "$2" = oxidized ] && { echo 4242; exit 0; }\n'
        f'exec {subprocess.run(["sh", "-c", "command -v id"], capture_output=True, text=True).stdout.strip()} "$@"\n')
    for tool in ("chown", "id"):
        (tmp_path / "bin" / tool).chmod(0o755)
    (conf / "config").write_text(CSV)
    (conf / "router.db").write_text("sw1.example.net:192.0.2.1:ios\n")
    keys = conf / "hostkeys"
    keys.mkdir()
    (keys / "known_hosts").write_text("")
    (keys / ".hidden").write_text("")
    (keys / "-n").write_text("")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret").write_text("")
    (keys / "link").symlink_to(outside / "secret")
    (keys / "sub").mkdir()
    (keys / "sub" / "deeper").write_text("")
    out, _ = start(env, script).communicate(timeout=10)
    here = os.path.realpath(keys)
    got = [ln for ln in calls.read_text().splitlines() if ln.startswith(f"{here}|")]
    assert sorted(got) == sorted(f"{here}|-h oxidized:oxidized -- ./{n}"
                                 for n in (".hidden", "-n", "known_hosts", "link", "sub")) + [
        f"{here}|-h oxidized:oxidized ."]
    assert "deeper" not in calls.read_text() and str(outside) not in calls.read_text()
    assert f"gave {keys} and 5 of the names in it back to the engine's user" in out
    assert "starting Oxidized" in out
    # a link in the folder's place: nothing changes
    calls.unlink()
    os.rename(keys, conf / "elsewhere")
    keys.symlink_to(outside)
    out, _ = start(env, script).communicate(timeout=10)
    assert not calls.exists() or str(outside) not in calls.read_text()
    assert "gave" not in out
    # a folder swapped in after stat saw it: cd -P lands elsewhere, and the
    # folder entered isn't the one seen (a stat that says so stands in)
    keys.unlink()
    os.rename(conf / "elsewhere", keys)
    real = subprocess.run(["sh", "-c", "command -v stat"], capture_output=True, text=True).stdout.strip()
    (tmp_path / "bin" / "stat").write_text(
        f'#!/bin/sh\n[ "$3" = . ] && {{ echo "directory|0:0"; exit 0; }}\nexec {real} "$@"\n')
    (tmp_path / "bin" / "stat").chmod(0o755)
    out, _ = start(env, script).communicate(timeout=10)
    assert f"{keys} changed while it was opened: left as it is" in out
    assert not any(ln.startswith(f"{here}|") for ln in calls.read_text().splitlines())
    assert "starting Oxidized" in out


@pytest.mark.skipif(not _gnu_stat(), reason="needs GNU stat, as the image has")
def test_hostkeys_names_read_as_files_a_dash_too_and_no_more_than_a_cap(engine, tmp_path):
    """GNU stat reads stdin for a name that is `-`, so the script reads
    ./- instead: a folder that is already the engine's user's changes
    nothing, at each start. It reads keys_max names at most."""
    env, args, script, conf = engine
    calls = tmp_path / "calls"
    (tmp_path / "bin" / "chown").write_text(f'#!/bin/sh\necho "$PWD|$*" >> "{calls}"\n')
    real = subprocess.run(["sh", "-c", "command -v id"], capture_output=True, text=True).stdout.strip()
    (tmp_path / "bin" / "id").write_text(   # the engine's user is the test's own
        f'#!/bin/sh\n[ "$2" = oxidized ] && exec {real} "$1"\nexec {real} "$@"\n')
    stats = tmp_path / "stats"
    real = subprocess.run(["sh", "-c", "command -v stat"], capture_output=True, text=True).stdout.strip()
    (tmp_path / "bin" / "stat").write_text(f'#!/bin/sh\necho "$PWD|$*" >> "{stats}"\nexec {real} "$@"\n')
    for tool in ("chown", "id", "stat"):
        (tmp_path / "bin" / tool).chmod(0o755)
    (conf / "config").write_text(CSV)
    (conf / "router.db").write_text("sw1.example.net:192.0.2.1:ios\n")
    keys = conf / "hostkeys"
    keys.mkdir()
    for name in ("-", "known_hosts"):
        (keys / name).write_text("")

    here = os.path.realpath(keys)

    def run():
        p = subprocess.Popen(["sh", str(script), "runsvdir", "-P", "/etc/service"], env=env,
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True)
        return p.communicate(timeout=60)[0]

    def changed():
        lines = calls.read_text().splitlines() if calls.exists() else []
        return [ln for ln in lines if ln.startswith(f"{here}|")]

    def read():     # the names that the script asked stat about, and empties the log
        lines = stats.read_text().splitlines() if stats.exists() else []
        stats.unlink(missing_ok=True)
        return [ln.split(" -- ", 1)[1] for ln in lines
                if ln.startswith(f"{here}|") and " -- " in ln]
    out = run()
    assert changed() == [] and "gave" not in out and "starting Oxidized" in out
    assert sorted(read()) == ["./-", "./known_hosts"]
    # more names than the cap: the rest are left, and the start goes on
    cap = int(re.search(r"^keys_max=(\d+)$", BACKUP.read_text(), re.M).group(1))
    for i in range(cap):
        (keys / f"n{i:05}").write_text("")
    out = run()
    assert f"{keys} has more than {cap} names: the rest are left as they are" in out
    assert changed() == [] and "starting Oxidized" in out and len(read()) == cap


def test_the_monitor_script_ends_by_handing_over_to_upstream_init(tmp_path):
    body = [ln for ln in MONITOR.read_text().splitlines()
            if ln.strip() and not ln.lstrip().startswith("#")]
    assert body[0] == "set -eu" and body[-1] == 'exec /init "$@"'
    assert body.count('exec /init "$@"') == 1


@pytest.mark.parametrize("name,upstream", [
    ("monitor", "librenms/librenms"), ("config-backup", "oxidized/oxidized")])
def test_each_image_is_one_pinned_upstream_plus_its_scripts(name, upstream):
    text = (ROOT / "images" / name / "Dockerfile").read_text()
    lines = [ln for ln in text.splitlines() if ln.strip() and not ln.startswith("#")]
    assert re.fullmatch(rf"FROM {upstream}:[0-9][^@\s]*@sha256:[0-9a-f]{{64}}", lines[0])
    copies = [ln.split()[1:] for ln in lines if ln.startswith("COPY ")]
    scripts = {"monitor": [["entrypoint.sh", "/usr/local/bin/patchbay-entrypoint"],
                           ["setup.sh", "/usr/local/bin/patchbay-setup"],
                           ["rotate-db.php", "/usr/local/lib/patchbay/rotate-db.php"],
                           # the change of an SNMP credential's secret (#415)
                           ["rotate-snmp.php", "/usr/local/lib/patchbay/rotate-snmp.php"]],
               "config-backup": [["entrypoint.sh", "/usr/local/bin/patchbay-entrypoint"],
                                 ["devices.sh", "/usr/local/lib/patchbay/devices.sh"],
                                 # what lists the models that this Oxidized has (#425)
                                 ["models.rb", "/usr/local/lib/patchbay/models.rb"],
                                 # its run hook, which records each run (#357)
                                 ["status.sh", "/usr/local/lib/patchbay/status.sh"],
                                 # its watcher, one more runit service (#356)
                                 ["watch.sh", "/etc/service/patchbay-watch/run"],
                                 # the host keys, one more runit service (#425)
                                 ["hostkeys.rb", "/etc/service/patchbay-hostkeys/run"],
                                 ["ssh_config", "/etc/ssh/ssh_config.d/patchbay.conf"]]}
    assert copies == scripts[name]
    assert not any(ln.split()[0] in {"ADD", "USER", "ENV"} for ln in lines)
    # the first RUN makes the link volume's mount point, as the engine's setup
    # leaves it, so a new volume's first mount copies that owner (#438)
    mount = {"monitor": "/run/patchbay/link", "config-backup": "/run/patchbay/link-config-backup"}[name]
    runs = [ln for ln in text.replace("\\\n", " ").splitlines() if ln.startswith("RUN ")]
    # config-backup has a second: the list of its models (#425), from
    # Oxidized's own loader, which the build checks, and a third: the check
    # that its net-ssh has each SSH algorithm that patchbay's settings take
    # (#448). Neither writes outside /usr/local/lib/patchbay
    assert len(runs) == {"monitor": 1, "config-backup": 3}[name]
    if name == "config-backup":
        assert runs[1].startswith("RUN ruby /usr/local/lib/patchbay/models.rb > "
                                  "/usr/local/lib/patchbay/models ")
        assert "grep -qx ios" in runs[1] and "grep -qx cisco" in runs[1]
        assert "--classes > /usr/local/lib/patchbay/model_classes" in runs[1]
        assert "grep -qx 'iosxe ios'" in runs[1]
        assert runs[2].startswith("RUN ruby -e 'load \"/etc/service/patchbay-hostkeys/run\";")
        assert "PatchbayHostKeys::SSH_ALGORITHMS" in runs[2] and "abort(" in runs[2]
        assert not re.search(r"File\.(write|open)|>|rm |mv |chmod|chown", runs[2].split("'", 1)[1])
    assert f"mkdir -m 750 {mount} " in runs[0] + " " and f"chown 0:10001 {mount}" in runs[0]
    if name == "config-backup":     # its own requests volume's, as patchbay's image makes it (#425)
        assert "mkdir -m 700 /run/patchbay/requests-config-backup " in runs[0] + " "
        assert "chown 10001:10001 /run/patchbay/requests-config-backup" in runs[0]
        assert "/run/patchbay/requests " not in runs[0] + " "   # never the monitoring engine's
