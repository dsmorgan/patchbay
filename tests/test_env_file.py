"""What patchbay copies from the env file into its environment, which the
processes it starts inherit (#664)."""

import os
import signal
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from patchbay import cli
from patchbay.config import environment, load_settings, not_copied

SRC = str(Path(cli.__file__).parents[1])
CANARY = "/canary/value"

SKIPPED = [
    "PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "PYTHONUSERBASE", "PYTHONWARNINGS",
    "PYTHONPYCACHEPREFIX", "PYTHON_GIL", "__PYVENV_LAUNCHER__",
    "LD_PRELOAD", "LD_LIBRARY_PATH", "LD_AUDIT", "DYLD_INSERT_LIBRARIES", "GLIBC_TUNABLES",
    "GCONV_PATH", "OPENSSL_CONF", "OPENSSL_MODULES", "SSLKEYLOGFILE",
    "BASH_ENV", "BASH_FUNC_ls%%", "ENV", "SHELLOPTS", "BASHOPTS", "IFS", "PS4", "ZDOTDIR",
    "PATH", "HOME", "XDG_CONFIG_HOME",
    "GIT_EXEC_PATH", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_COUNT", "GIT_DIR", "GIT_COMMON_DIR",
    "GIT_WORK_TREE"]
COPIED = [
    "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY", "https_proxy", "no_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "TZ", "LANG",
    # a plugin's own, one that starts like a skipped one included
    "EXAMPLE_PLAIN_URL", "GIT_TOKEN", "GIT_URL", "PYTHONANYWHERE_TOKEN", "MY_PATH", "HOMELAB_URL",
    "ENVOY_URL", "PATHFINDER_TOKEN"]


@pytest.fixture()
def env_file(clean_env, tmp_path):
    """Writes the env file. The process has none of its names, and what a
    test copies into the environment doesn't outlive it."""
    path = tmp_path / ".env"

    def write(*names, value=CANARY):
        path.write_text("".join(f"{n}={value}\n" for n in names))
        return path
    kept = {k: v for k, v in os.environ.items() if k not in SKIPPED + COPIED}
    clean_env.setattr(os, "environ", kept)
    kept["PATCHBAY_ENV"] = str(path)
    return write


@pytest.mark.parametrize("name", SKIPPED)
def test_a_variable_that_changes_how_programs_run_isnt_copied(env_file, name):
    env_file(name)
    load_settings()
    assert name not in os.environ and not_copied(environment()) == [name]


@pytest.mark.parametrize("name", COPIED)
def test_every_other_variable_is_copied(env_file, name):
    env_file(name)
    load_settings()
    assert os.environ[name] == CANARY and not_copied(environment()) == []


def test_what_the_container_sets_stays(env_file):
    env_file("PYTHONPATH", "LD_LIBRARY_PATH", "NO_PROXY")
    os.environ.update(PYTHONPATH="/own", LD_LIBRARY_PATH="", NO_PROXY="own")
    load_settings()
    assert [os.environ[n] for n in ("PYTHONPATH", "LD_LIBRARY_PATH", "NO_PROXY")] == ["/own", "", "own"]
    assert not_copied(environment()) == []      # the file's line changes nothing, as before


def _process_env(tmp_path, **own):
    keep = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "TMPDIR", "TZ")}
    return {**keep, "PATCHBAY_ENV": str(tmp_path / ".env"),
            "PATCHBAY_DB": str(tmp_path / "p.db"), **own}


def test_a_child_process_runs_no_code_that_the_env_file_names(tmp_path):
    """For real: Python imports sitecustomize from PYTHONPATH as it starts."""
    planted, ran = tmp_path / "planted", tmp_path / "ran"
    planted.mkdir()
    (planted / "sitecustomize.py").write_text(f"open({str(ran)!r}, 'w').close()\n")
    (tmp_path / ".env").write_text(f"PYTHONPATH={planted}\nEXAMPLE_PLAIN_URL=mine\n")
    code = (f"import subprocess, sys; sys.path.insert(0, {SRC!r})\n"
            "from patchbay.config import load_settings\n"
            "load_settings()\n"
            "subprocess.run([sys.executable, '-c', "
            "'import os; print(os.environ[\"EXAMPLE_PLAIN_URL\"])'], check=True)\n")
    r = subprocess.run([sys.executable, "-c", code], env=_process_env(tmp_path),
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "mine"       # the child did get the file's other variable
    assert not ran.exists()


def test_the_poller_names_them_once_and_not_on_every_poll(tmp_path):
    (tmp_path / ".env").write_text(f"PYTHONUSERBASE={CANARY}\nBASH_ENV={CANARY}\nNO_PROXY=x\n")
    p = subprocess.Popen([sys.executable, "-m", "patchbay", "poller"],
                         env=_process_env(tmp_path, PYTHONPATH=SRC, PATCHBAY_POLL_INTERVAL="1"),
                         stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    stop = threading.Timer(90, p.kill)      # a poller that never polls ends the read below
    stop.start()
    try:
        lines, polls = [], 0
        for line in p.stderr:
            lines.append(line)
            polls += "no data sources" in line
            if polls == 2:
                break
        p.send_signal(signal.SIGTERM)
        rest = p.communicate(timeout=30)[1]
    finally:
        stop.cancel()
        if p.poll() is None:
            p.kill()
    err = "".join(lines) + rest
    assert polls == 2, err
    assert err.count("PYTHONUSERBASE") == err.count("BASH_ENV") == 1
    assert "PYTHONUSERBASE, BASH_ENV" in err
    assert CANARY not in err and "NO_PROXY" not in err


def test_the_web_service_names_them_once(env_file, monkeypatch, capsys):
    import uvicorn

    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: load_settings())
    monkeypatch.setattr(cli.dns_fallback, "install", lambda: None)
    env_file("LD_PRELOAD", "NO_PROXY")
    assert cli.main(["web"]) == 0
    out = capsys.readouterr()
    assert out.err.count("LD_PRELOAD") == 1 and "LD_PRELOAD" not in out.out
    assert CANARY not in out.err + out.out and "NO_PROXY" not in out.err


def test_a_service_with_nothing_to_skip_says_nothing(env_file, capsys):
    env_file("NO_PROXY", "EXAMPLE_PLAIN_URL")
    cli._warn_not_copied()
    assert capsys.readouterr().err == ""
