"""The engine images' startup scripts (#336): the config backup script holds
the engine back until the device list is usable, and hands over to upstream's
entrypoint with the original command; the monitor script is a pass-through."""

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
    """A fake `dumb-init` first on PATH: it records how it was called."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "dumb-init"
    fake.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$ENGINE_ARGS"\n')
    fake.chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}",
           "ENGINE_ARGS": str(tmp_path / "args"), "PATCHBAY_WAIT_SECONDS": "1"}
    env.pop("PATCHBAY_DEVICE_LIST", None)
    return env, tmp_path / "args"


def start(env, list_path):
    return subprocess.Popen(
        ["sh", str(BACKUP), "runsvdir", "-P", "/etc/service"],
        env={**env, "PATCHBAY_DEVICE_LIST": str(list_path)},
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def test_starts_the_engine_when_a_device_line_exists(engine, tmp_path):
    env, args = engine
    router = tmp_path / "router.db"
    router.write_text("# header\n\nsw1.example.net:192.0.2.1:ios\n")
    out, _ = start(env, router).communicate(timeout=10)
    assert args.read_text().split() == ["--", "runsvdir", "-P", "/etc/service"]
    assert "starting Oxidized" in out


@pytest.mark.parametrize("content", [None, "", "\n   \n", "# only a comment\n  # another\n"])
def test_waits_while_the_list_is_missing_or_empty_then_starts(engine, tmp_path, content):
    env, args = engine
    router = tmp_path / "router.db"
    if content is not None:
        router.write_text(content)
    p = start(env, router)
    time.sleep(2.5)
    assert p.poll() is None, "the script must wait, not exit"
    assert not args.exists(), "the engine must not start without a device"
    router.write_text("sw1.example.net:192.0.2.1:ios\n")
    out, _ = p.communicate(timeout=10)
    assert p.returncode == 0
    assert args.exists()
    assert "waiting for a device list" in out
    assert str(router) in out


def test_names_an_unreadable_list(engine, tmp_path):
    env, args = engine
    if os.getuid() == 0:
        pytest.skip("root reads everything")
    router = tmp_path / "router.db"
    router.write_text("sw1.example.net:192.0.2.1:ios\n")
    router.chmod(0)
    p = start(env, router)
    time.sleep(1.5)
    router.chmod(0o600)
    out, _ = p.communicate(timeout=10)
    assert "is not readable" in out


def test_names_a_directory_at_the_list_path(engine, tmp_path):
    env, args = engine
    (tmp_path / "router.db").mkdir()
    p = start(env, tmp_path / "router.db")
    time.sleep(1.5)
    p.send_signal(signal.SIGTERM)
    out, _ = p.communicate(timeout=5)
    assert "is a directory" in out


def test_a_bad_wait_setting_falls_back_instead_of_spinning(engine, tmp_path):
    env, args = engine
    p = start({**env, "PATCHBAY_WAIT_SECONDS": "abc"}, tmp_path / "router.db")
    time.sleep(2)
    p.send_signal(signal.SIGTERM)
    out, _ = p.communicate(timeout=5)
    assert out.count("waiting for a device list") == 1


def test_a_stop_signal_ends_the_wait_quickly(engine, tmp_path):
    env, args = engine
    p = start(env, tmp_path / "router.db")
    time.sleep(1)
    p.send_signal(signal.SIGTERM)
    out, _ = p.communicate(timeout=5)
    assert p.returncode == 0
    assert not args.exists()


def test_an_empty_device_list_setting_skips_the_wait(engine):
    env, args = engine
    p = subprocess.run(["sh", str(BACKUP), "runsvdir"], text=True, timeout=10,
                       env={**env, "PATCHBAY_DEVICE_LIST": ""}, capture_output=True)
    assert p.returncode == 0
    assert args.read_text().split() == ["--", "runsvdir"]


def test_the_monitor_script_only_hands_over_to_upstream_init(tmp_path):
    body = [ln for ln in MONITOR.read_text().splitlines()
            if ln.strip() and not ln.lstrip().startswith("#")]
    assert body == ["set -eu", 'exec /init "$@"']


@pytest.mark.parametrize("name,upstream", [
    ("monitor", "librenms/librenms"), ("config-backup", "oxidized/oxidized")])
def test_each_image_is_one_pinned_upstream_plus_one_script(name, upstream):
    text = (ROOT / "images" / name / "Dockerfile").read_text()
    lines = [ln for ln in text.splitlines() if ln.strip() and not ln.startswith("#")]
    assert re.fullmatch(rf"FROM {upstream}:[0-9][^@\s]*@sha256:[0-9a-f]{{64}}", lines[0])
    assert sum(ln.startswith("COPY ") for ln in lines) == 1
    assert not any(ln.split()[0] in {"RUN", "ADD", "USER", "ENV"} for ln in lines)
