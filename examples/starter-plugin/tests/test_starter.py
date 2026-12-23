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
from unittest.mock import MagicMock

import pytest

import patchbay_starter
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

    def __init__(self, address: str, token: str, clients: bool = True) -> None:
        self.mine = {"address": address, "token": token, "site": None, "clients": clients}

    def values_for(self, name: str) -> dict:
        return self.mine

    def verify_for(self, name: str) -> bool:
        return True


def test_the_connection_test(server):
    StarterCollector().test_connection(Settings(url(server), TOKEN))
    with pytest.raises(Exception, match="401"):
        StarterCollector().test_connection(Settings(url(server), "FAKE-wrong-token"))


def test_the_connection_test_tries_the_clients_too(server):
    del server.lists["/api/clients"]        # a token that can't read them
    with pytest.raises(Exception, match="404"):
        StarterCollector().test_connection(Settings(url(server), TOKEN))
    StarterCollector().test_connection(Settings(url(server), TOKEN, clients=False))


# --- what `patchbay show` doesn't print -------------------------------------------
# It has no ports and no VLAN names. These tests put a recorder in place of
# patchbay's helpers, and look at what the collector asks them to store.

@pytest.fixture()
def stored(monkeypatch, server):
    """Collect once, and return the recorder: stored.retire_interfaces, and so on."""
    def collect():
        db = MagicMock()
        monkeypatch.setattr(patchbay_starter, "db", db)
        StarterCollector().collect(Settings(url(server), TOKEN), None)
        return db
    return collect


def change(server, path, how):
    server.lists[path] = [how(dict(row)) for row in server.lists[path]]


def without(*fields):
    return lambda row: {k: v for k, v in row.items() if k not in fields}


def test_an_answer_without_ports_keeps_the_stored_ones(stored, server):
    change(server, "/api/devices", without("ports"))
    db = stored()
    assert [c.kwargs["keep"] for c in db.retire_interfaces.call_args_list] == [None] * 3


def test_a_device_with_no_port_left_loses_them(stored, server):
    change(server, "/api/devices", lambda d: {**d, "ports": []})
    db = stored()
    assert [c.kwargs["keep"] for c in db.retire_interfaces.call_args_list] == [[]] * 3


def test_a_device_that_is_down_reports_no_port_state(stored, server):
    change(server, "/api/devices", lambda d: {**d, "up": False})
    ports = stored().upsert_interface.call_args_list
    assert ports
    for c in ports:
        assert c.kwargs["oper_status"] is None and c.kwargs["speed_bps"] is None


def test_clients_without_a_vlan_field_keep_the_stored_vlans(stored, server):
    change(server, "/api/clients", without("vlan"))
    assert stored().save_vlans.call_args.kwargs["rows"] is None


def test_a_vlan_field_on_only_some_clients_keeps_the_stored_vlans(stored, server):
    first, *rest = server.lists["/api/clients"]
    server.lists["/api/clients"] = [first, *(without("vlan")(c) for c in rest)]
    assert rest and stored().save_vlans.call_args.kwargs["rows"] is None
