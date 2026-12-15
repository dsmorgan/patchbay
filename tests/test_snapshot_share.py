"""Delivering snapshots to the stack file's share without an env variable
(#342): the switch on Settings, the old variable that wins, a missing share,
the modes of the copies, and backups that never go there."""

from __future__ import annotations

import dataclasses
import os
import stat

import pytest
from fastapi.testclient import TestClient

from patchbay import config, cli, data_modes, db as pdb
from patchbay import scheduled_backup as sb
from patchbay.config import load_settings
from patchbay.snapshot import write_snapshot


@pytest.fixture
def share(clean_env, tmp_path, monkeypatch):
    """A mounted share: a folder that counts as the mount."""
    d = tmp_path / "share"
    d.mkdir()
    monkeypatch.setattr(config, "SHARE_DIR", str(d))
    monkeypatch.setattr(config, "share_mounted", lambda path=str(d): True)
    clean_env.setenv("PATCHBAY_SNAPSHOT_DIR", str(tmp_path / "snaps"))
    with pdb.connect(str(tmp_path / "test.db")) as c:
        pdb.init(c)
    return d


def switch(on: bool) -> None:
    from tests.test_settings import put, stored as saved

    path = os.environ["PATCHBAY_DB"]
    put(path, {**saved(path).doc, "snapshot_share": on})


def test_the_switch_is_off_by_default_and_delivers_nothing(share):
    s = load_settings()
    assert s.snapshot_share is False and s.snapshot_deliver_dir is None
    write_snapshot(s)
    assert list(share.iterdir()) == []


def test_the_switch_delivers_with_todays_layout_and_modes(share):
    switch(True)
    s = load_settings()
    assert (s.snapshot_deliver_dir, s.snapshot_deliver_from) == (str(share), "share")
    path = write_snapshot(s)
    year = share / path.parent.name
    for f in (year / path.name, share / "patchbay-latest.html"):
        assert f.exists()
        assert stat.S_IMODE(f.stat().st_mode) == 0o644      # a sync client reads it
    assert stat.S_IMODE(year.stat().st_mode) == 0o755
    # the local copy stays private
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert not list(share.rglob(".*.part"))


def test_the_old_variable_still_wins(share, clean_env, tmp_path):
    switch(True)
    clean_env.setenv("PATCHBAY_SNAPSHOT_DELIVER_DIR", str(tmp_path / "offsite"))
    s = load_settings()
    assert (s.snapshot_deliver_dir, s.snapshot_deliver_from) == (str(tmp_path / "offsite"), "env")
    write_snapshot(s)
    assert (tmp_path / "offsite" / "patchbay-latest.html").exists()
    assert list(share.iterdir()) == []


def test_the_old_variable_works_with_the_switch_off_and_no_share(clean_env, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "share_mounted", lambda path="/share": False)
    clean_env.setenv("PATCHBAY_SNAPSHOT_DELIVER_DIR", str(tmp_path / "offsite"))
    s = load_settings()
    assert (s.snapshot_deliver_dir, s.snapshot_deliver_from) == (str(tmp_path / "offsite"), "env")


def test_without_a_mount_the_switch_delivers_nothing(clean_env, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "share_mounted", lambda path="/share": False)
    with pdb.connect(str(tmp_path / "test.db")) as c:
        pdb.init(c)
    switch(True)
    s = load_settings()
    assert s.snapshot_share is True and s.snapshot_deliver_dir is None


def test_a_directory_that_isnt_a_mount_is_no_share(tmp_path):
    # the image has an empty /share of its own
    assert config.share_mounted(str(tmp_path)) is False
    assert config.share_mounted(str(tmp_path / "missing")) is False


def test_settings_says_what_holds_each_case(share, clean_env, tmp_path, monkeypatch):
    import patchbay.web as web

    client = TestClient(web.app)
    page = client.get("/settings/backups").text
    assert "Deliver snapshot copies to the share" in page and "PATCHBAY_SHARE" in page
    assert "Snapshot copies don't go there" in page
    switch(True)
    assert "delivers snapshot copies to the share" in client.get("/settings/backups").text
    clean_env.setenv("PATCHBAY_SNAPSHOT_DELIVER_DIR", str(tmp_path / "offsite"))
    page = client.get("/settings/backups").text
    assert "The env file sets the folder" in page and str(tmp_path / "offsite") in page
    clean_env.delenv("PATCHBAY_SNAPSHOT_DELIVER_DIR")
    monkeypatch.setattr(config, "share_mounted", lambda path="/share": False)
    page = client.get("/settings/backups").text
    assert "There is no share" in page and "delivers nothing" in page


def test_the_switch_saves_from_settings(share):
    import patchbay.web as web
    from tests.test_settings import set_value

    client = TestClient(web.app)
    assert set_value(client, "snapshot_share", "on").status_code == 200
    assert load_settings().snapshot_share is True
    assert set_value(client, "snapshot_share", "").status_code == 200
    assert load_settings().snapshot_share is False


def test_a_backup_never_goes_to_the_share(share):
    switch(True)
    s = load_settings()
    inside = dataclasses.replace(s, db_path=str(share / "patchbay.db"))
    os.makedirs(share / "backups", exist_ok=True)
    result = sb.take(inside, 1_800_000_000)
    assert result["ok"] is False and "delivery directory" in result["error"]
    assert not list((share / "backups").iterdir())


def test_patchbay_backup_refuses_the_share(share, capsys):
    switch(True)
    assert cli.main(["backup", str(share / "out.db")]) == 2
    assert "the share" in capsys.readouterr().err
    assert not (share / "out.db").exists()


def test_start_up_keeps_the_mode_tightening_out_of_the_share(share, clean_env, tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(data_modes, "tighten", lambda *a, **k: seen.append(a[3]) or [])
    data_modes.tighten_at_start(dict(os.environ))
    assert seen == [str(share)]


def test_a_backup_never_goes_to_a_mounted_share_whatever_the_switch(share, clean_env, tmp_path, capsys):
    # switch off, the default
    assert cli.main(["backup", str(share / "out.db")]) == 2
    assert not (share / "out.db").exists()
    # the old variable names another folder
    clean_env.setenv("PATCHBAY_SNAPSHOT_DELIVER_DIR", str(tmp_path / "offsite"))
    assert cli.main(["backup", str(share / "out.db")]) == 2
    assert "the share" in capsys.readouterr().err
    inside = dataclasses.replace(load_settings(), db_path=str(share / "patchbay.db"))
    os.makedirs(share / "backups", exist_ok=True)
    assert sb.take(inside, 1_800_000_000)["ok"] is False
    assert not list((share / "backups").iterdir())


def test_share_help_follows_how_patchbay_runs(share, clean_env):
    import patchbay.web as web

    client = TestClient(web.app)
    clean_env.delenv("container", raising=False)
    def help_text():
        page = client.get("/settings/backups").text
        return page.split('id="l-snapshot_share"')[1].split("</fieldset>")[0]

    page = help_text()
    assert "PATCHBAY_SHARE in the .env file" in page and "drop-in" not in page
    clean_env.setenv("container", "podman")
    page = help_text()
    assert "drop-in" in page and "systemctl --user restart patchbay" in page
    assert "docker compose up" not in page and "PATCHBAY_SHARE in the .env" not in page
