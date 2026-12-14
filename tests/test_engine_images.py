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
    # Oxidized's own loader, which the build checks
    assert len(runs) == {"monitor": 1, "config-backup": 2}[name]
    if name == "config-backup":
        assert runs[1].startswith("RUN ruby /usr/local/lib/patchbay/models.rb > "
                                  "/usr/local/lib/patchbay/models ")
        assert "grep -qx ios" in runs[1] and "grep -qx cisco" in runs[1]
    assert f"mkdir -m 750 {mount} " in runs[0] + " " and f"chown 0:10001 {mount}" in runs[0]
    if name == "config-backup":     # its own requests volume's, as patchbay's image makes it (#425)
        assert "mkdir -m 700 /run/patchbay/requests-config-backup " in runs[0] + " "
        assert "chown 10001:10001 /run/patchbay/requests-config-backup" in runs[0]
        assert "/run/patchbay/requests " not in runs[0] + " "   # never the monitoring engine's
