"""The plugin against the made-up server, with patchbay installed.

A poll runs as it does for a user: `patchbay settings import` sets the plugin
up, `patchbay poll` polls, and `patchbay show` prints what patchbay stored. So
the tests don't depend on patchbay's code or tables.
"""
from __future__ import annotations

import os
import subprocess
import sys
import threading

import pytest

from made_up_server import Server
from patchbay_starter import StarterCollector

TOKEN = "FAKE-starter-token"


@pytest.fixture()
def server():
    s = Server(("127.0.0.1", 0), TOKEN)
    thread = threading.Thread(target=s.serve_forever, daemon=True)
    thread.start()
    yield s
    s.shutdown()
    s.server_close()


def url(server: Server) -> str:
    return f"http://127.0.0.1:{server.server_address[1]}"


class Install:
    """patchbay with a database of its own, and nothing of yours."""

    def __init__(self, folder) -> None:
        self.folder = folder
        self.env = {"PATH": os.environ.get("PATH", ""), "PATCHBAY_ENV": os.devnull,
                    "PATCHBAY_DB": str(folder / "patchbay.db")}
        self.run("show", "devices")     # creates the database

    def run(self, *args: str, code: int = 0, **env: str) -> str:
        r = subprocess.run([sys.executable, "-m", "patchbay", *args], cwd=self.folder,
                           env={**self.env, **env}, capture_output=True, text=True, timeout=60)
        out = r.stdout + r.stderr
        assert r.returncode == code, out
        return out

    def set_up(self, address: str, token: str) -> None:
        file = self.folder / "settings.toml"
        file.write_text(f"""
update_check = false
backup_schedule = false

[[plugins]]
source = "starter"
[plugins.settings]
address = "{address}"
[plugins.secret_env]
token = "STARTER_TOKEN_SECRET"
""")
        self.run("settings", "import", str(file), STARTER_TOKEN_SECRET=token)

    def show(self, table: str) -> str:
        return self.run("show", table)


@pytest.fixture()
def patchbay(tmp_path):
    return Install(tmp_path)


def test_a_good_poll(patchbay, server):
    patchbay.set_up(url(server), TOKEN)
    out = patchbay.run("poll")
    assert "3 devices, 2 clients" in out and TOKEN not in out
    devices = patchbay.show("devices")
    for name in ("starter-sw1", "starter-ap1", "starter-ap2"):
        assert name in devices
    assert "starter-ap1" in patchbay.show("links")
    assert "starter-laptop" in patchbay.show("endpoints")


def test_a_refused_token(patchbay, server):
    patchbay.set_up(url(server), "FAKE-wrong-token")
    out = patchbay.run("poll", code=1)
    assert "401" in out and "FAKE-wrong-token" not in out
    assert "starter-" not in patchbay.show("devices")


def test_a_device_that_disappears(patchbay, server):
    patchbay.set_up(url(server), TOKEN)
    patchbay.run("poll")
    server.lists["/api/devices"] = [d for d in server.lists["/api/devices"]
                                    if d["name"] != "starter-ap2"]
    server.lists["/api/clients"] = server.lists["/api/clients"][:1]
    patchbay.run("poll")
    devices = patchbay.show("devices")
    assert "starter-ap1" in devices and "starter-ap2" not in devices
    assert "starter-ap2" not in patchbay.show("links") + patchbay.show("endpoints")


def test_an_empty_answer_removes_no_device(patchbay, server):
    patchbay.set_up(url(server), TOKEN)
    patchbay.run("poll")
    server.lists["/api/devices"] = []
    patchbay.run("poll")
    assert "starter-ap1" in patchbay.show("devices")


class Settings:
    """What the collector asks patchbay's settings for."""

    def __init__(self, address: str, token: str) -> None:
        self.mine = {"address": address, "token": token, "site": None, "clients": True}

    def values_for(self, name: str) -> dict:
        return self.mine

    def verify_for(self, name: str) -> bool:
        return True


def test_the_connection_test(server):
    StarterCollector().test_connection(Settings(url(server), TOKEN))
    with pytest.raises(Exception, match="401"):
        StarterCollector().test_connection(Settings(url(server), "FAKE-wrong-token"))
