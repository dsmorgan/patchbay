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
    "PATH", "HOME"]
COPIED = [
    "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY", "https_proxy", "no_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "TZ", "LANG",
    "LC_ALL", "FORWARDED_ALLOW_IPS", "PATCHBAY_ALLOWED_HOSTS"]
# a plugin's, from before it had to declare its settings (#717), and any other
IGNORED = ["EXAMPLE_PLAIN_URL", "GIT_TOKEN", "GIT_TEST_FSMONITOR", "PYTHONANYWHERE_TOKEN", "MY_PATH",
           "ENVOY_URL"]


@pytest.fixture()
def env_file(clean_env, tmp_path):
    """Writes the env file. The process has none of its names, and what a
    test copies into the environment doesn't outlive it."""
    path = tmp_path / ".env"

    def write(*names, value=CANARY):
        path.write_text("".join(f"{n}={value}\n" for n in names))
        return path
    kept = {k: v for k, v in os.environ.items() if k not in SKIPPED + COPIED + IGNORED}
    clean_env.setattr(os, "environ", kept)
    kept["PATCHBAY_ENV"] = str(path)
    return write


@pytest.mark.parametrize("name", SKIPPED)
def test_a_variable_that_changes_how_programs_run_isnt_copied(env_file, name):
    env_file(name)
    load_settings()
    assert name not in os.environ and not_copied(environment()) == [name]


@pytest.mark.parametrize("name", COPIED)
def test_a_variable_that_the_libraries_read_is_copied(env_file, name):
    env_file(name)
    load_settings()
    assert os.environ[name] == CANARY and not_copied(environment()) == []


@pytest.mark.parametrize("name", IGNORED)
def test_no_other_variable_is_copied(env_file, name):
    env_file(name)
    load_settings()
    assert name not in os.environ and not_copied(environment()) == []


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
    (tmp_path / ".env").write_text(f"PYTHONPATH={planted}\nNO_PROXY=mine\n")
    code = (f"import subprocess, sys; sys.path.insert(0, {SRC!r})\n"
            "from patchbay.config import load_settings\n"
            "load_settings()\n"
            "subprocess.run([sys.executable, '-c', "
            "'import os; print(os.environ[\"NO_PROXY\"])'], check=True)\n")
    r = subprocess.run([sys.executable, "-c", code], env=_process_env(tmp_path),
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "mine"       # the child did get the file's other variable
    assert not ran.exists()


def test_the_build_labels_git_gets_none_of_the_environment(tmp_path):
    """For real: git runs the command that GIT_TEST_FSMONITOR names."""
    repo, hook, ran = tmp_path / "repo", tmp_path / "hook", tmp_path / "ran"
    repo.mkdir()
    hook.write_text(f"#!/bin/sh\n: > '{ran}'\n")
    hook.chmod(0o755)
    (repo / "web.py").write_text("")
    own = _process_env(tmp_path)

    def git(*args, **more):
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.net",
                        "-c", "commit.gpgsign=false", *args], env={**own, **more}, check=True,
                       capture_output=True, timeout=60)
    git("init")
    git("add", ".")
    git("commit", "-m", "x")
    git("status", GIT_TEST_FSMONITOR=str(hook))
    assert ran.exists()         # this git does run it, so the check below means something
    ran.unlink()
    code = ("import os\n"
            "from patchbay.config import load_settings\n"
            "load_settings()\n"
            f"os.environ['GIT_TEST_FSMONITOR'] = {str(hook)!r}\n"
            "from patchbay import web\n"
            f"web.__file__ = {str(repo / 'web.py')!r}\n"
            "del os.environ['PATCHBAY_BUILD']\n"
            "print(web._build_version())\n")
    r = subprocess.run([sys.executable, "-c", code],
                       env={**own, "PYTHONPATH": SRC, "PATCHBAY_BUILD": "imported"},
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    assert "+" in r.stdout      # git still answered
    assert not ran.exists()


def test_a_name_that_no_environment_can_hold_is_skipped(env_file):
    env_file("'EXAMPLE=x'", "NO_PROXY")
    load_settings()
    assert not_copied(environment()) == ["EXAMPLE=x"]
    assert os.environ["NO_PROXY"] == CANARY and "EXAMPLE=x" not in os.environ


def test_a_skipped_name_cant_forge_a_log_line(env_file, capsys):
    env_file("'LD_A\n[ok]   forged\x1b[2K\u202e'", "LD_B")
    cli._warn_not_copied()
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and err.endswith("\n") and "LD_B" in err
    assert "\x1b" not in err and "\u202e" not in err and "LD_A\\n" in err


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
