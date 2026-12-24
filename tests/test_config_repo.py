"""The managed config backup engine's history, read from its files (#357).

When patchbay writes the engine's config, the engine's web listener is off,
and patchbay reads the device list, the last runs, the versions, and the
config text from the folder that the two share. The Configs pages, the VLAN
parsing, the snapshot, and the MCP config tools must show what they show
from Oxidized's web API, with the same redaction. These tests build one
engine's history twice, as a git repository with the files beside it and as
the web API's answers, and compare what every surface makes of each. They
also check that reading never writes to the repository.
"""

import hashlib
import json
import os
import stat
import subprocess
import time
import types
from pathlib import Path

import httpx
import pytest
from dulwich.objects import Blob, Commit, Tree
from dulwich.repo import Repo
from fastapi.testclient import TestClient

from patchbay import config_backup as cb, config_repo, config_view, db, managed, stack_health
from patchbay.config import load_settings

ROOT = Path(__file__).resolve().parents[1]
IMAGE = ROOT / "images" / "config-backup"
LINK = {"format": 1, "role": "config-backup", "engine": "oxidized",
        "address": "http://config-backup:8888", "created": "2026-12-13T00:00:00Z"}
# three days ago, on the hour: inside config_changes' window
T0 = (int(time.time()) // 3600 - 72) * 3600
AUTHOR = b"oxidized <oxidized@example.net>"

# enough lines that config_diff shows a diff (DIFF_MIN_FILE_LINES)
PAD = "".join(f"ip route 198.51.100.{i}/32 192.0.2.1\n" for i in range(30))
SW1_V1 = (PAD + "ver 08.0.30\nhostname sw1\nenable super-user-password 8 $1$FAKEh$first\n"
          "snmp-server community FAKEcommOne ro\n"
          "vlan 1 name DEFAULT-VLAN by port\n"
          "vlan 22 name lab by port\n tagged ethe 1/1/1\n untagged ethe 1/1/2\n")
SW1_V2 = (PAD + "ver 08.0.30\nhostname sw1\nenable super-user-password 8 $1$FAKEh$second\n"
          "snmp-server community FAKEcommTwo ro\n"
          "vlan 1 name DEFAULT-VLAN by port\n"
          "vlan 22 name lab by port\n tagged ethe 1/1/1\n untagged ethe 1/1/2\n"
          "vlan 30 name cams by port\n tagged ethe 1/1/1\n untagged ethe 1/1/3\n")
SW2_V1 = (PAD.replace("\n", "\r\n") + "vlan database\r\nvlan 13,24\r\nexit\r\nsnmp-server community FAKEng ro\r\n"
          "interface 1/0/1\r\nswitchport mode access\r\nswitchport access vlan 13\r\nexit\r\n")
SW2_V2 = (PAD + "vlan database\nvlan 13,24\nexit\nsnmp-server community FAKEng ro\n"
          "users passwd admin encrypted FAKEpw\n"
          "interface 1/0/1\nswitchport mode access\nswitchport access vlan 24\nexit\n")
# no line end on the last line, as a device can send it
SW4_V1 = "hostname sw4\nenable secret 5 $1$mERr$FAKEsec\ninterface Gi1/0/1\n description up"
SECRETS = ("FAKEh$first", "FAKEh$second", "FAKEcommOne", "FAKEcommTwo", "FAKEng", "FAKEpw",
           "FAKEsec", "login-Pa55")

# (node, text, epoch, timezone offset in seconds): one commit each, in order
STEPS = [("sw1", SW1_V1, T0, 0), ("sw2", SW2_V1, T0 + 3600, 0),
         ("sw1", SW1_V2, T0 + 7200, 0), ("sw4", SW4_V1, T0 + 10800, 0),
         ("sw2", SW2_V2, T0 + 14400, -21600)]
# router.db as patchbay writes it, and the hook's last runs
DEVICES = [("sw1", "192.0.2.11", "ironware"), ("sw2", "192.0.2.12", "netgear"),
           ("sw3", "192.0.2.13", "ios"), ("sw4", "192.0.2.14", "ios")]
RUNS = {"sw1": ("success", T0 + 20000, "IronWare"), "sw2": ("success", T0 + 20100, "Netgear"),
        "sw4": ("no_connection", T0 + 20200, "IOS")}


def _utc(epoch):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _at(epoch, offset):
    from datetime import datetime, timedelta, timezone
    return datetime.fromtimestamp(epoch, timezone(timedelta(seconds=offset))).strftime(
        "%Y-%m-%d %H:%M:%S %z")


def build_repo(path: Path, steps) -> list[str]:
    """A bare repository as Oxidized's git output keeps it: one file for each
    node at the top, one commit for each change. Returns the commit ids."""
    repo = Repo.init_bare(str(path), mkdir=True) if not (path / "objects").is_dir() else Repo(str(path))
    try:
        head = repo.refs[b"HEAD"] if b"HEAD" in repo.refs else None
    except KeyError:
        head = None
    files: dict[str, bytes] = {}
    if head is not None:
        tree = repo[repo[head].tree]
        files = {n.decode(): repo[sha].data for n, _, sha in tree.iteritems()}
    ids = []
    for node, text, epoch, offset in steps:
        files[node] = text.encode()
        tree = Tree()
        for name, data in files.items():
            blob = Blob.from_string(data)
            repo.object_store.add_object(blob)
            tree.add(name.encode(), 0o100644, blob.id)
        repo.object_store.add_object(tree)
        c = Commit()
        c.tree = tree.id
        c.parents = [head] if head else []
        c.author = c.committer = AUTHOR
        c.author_time = c.commit_time = epoch
        c.author_timezone = c.commit_timezone = offset
        c.message = f"update {node}\n".encode()
        repo.object_store.add_object(c)
        head = c.id
        ids.append(c.id.decode())
    repo.refs[b"refs/heads/master"] = head
    repo.close()
    return ids


def _history():
    """node -> versions, newest first, as the web API lists them."""
    out: dict[str, list[dict]] = {}
    for (node, text, epoch, offset), oid in zip(STEPS, IDS):
        out.setdefault(node, []).insert(0, {
            "oid": oid, "time": _at(epoch, offset),
            "author": {"name": "oxidized", "email": "oxidized@example.net",
                       "time": _at(epoch, offset)},
            "message": f"update {node}\n", "text": text})
    return out


def write_engine(configs: Path, runs=RUNS) -> None:
    """The engine's folder: patchbay's config and device list, the hook's
    files, and the repository."""
    configs.mkdir(exist_ok=True)
    (configs / "config").write_text(cb.CONFIG_TEXT)
    (configs / "router.db").write_text(cb.LIST_HEAD + "".join(
        f"{n}\t{a}\t{m}\tbackup\tlogin-Pa55\n" for n, a, m in DEVICES))
    (configs / "status").mkdir(exist_ok=True)
    for name, (status, end, model) in runs.items():
        (configs / "status" / name).write_text(f"1\t{name}\t{status}\t{end}\t{model}\n")


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    """The repository, built once: its commit ids feed the web API's answers."""
    path = tmp_path_factory.mktemp("repo") / "configs.git"
    global IDS
    IDS = build_repo(path, STEPS)
    return path


IDS: list[str] = []


@pytest.fixture()
def engine(tmp_path, monkeypatch, clean_env, built):
    """A managed config backup engine whose config patchbay wrote."""
    import shutil
    link, configs = tmp_path / "link-config-backup", tmp_path / "configs"
    link.mkdir()
    (link / "config-backup.json").write_text(json.dumps(LINK))
    write_engine(configs)
    (configs / "repo").mkdir()
    shutil.copytree(built, configs / "repo" / "configs.git")
    monkeypatch.setattr(managed, "CONFIG_BACKUP_DIR", str(link))
    monkeypatch.setattr(managed, "LINK_DIR", str(tmp_path / "no-link"))
    monkeypatch.setattr(cb, "CONFIGS_DIR", str(configs))
    return types.SimpleNamespace(link=link, configs=configs, repo=configs / "repo" / "configs.git")


def api_handler(seen=None):
    """Oxidized's web API (oxidized-web 0.19) over the same history."""
    hist = _history()

    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        p = request.url.path
        if p == "/nodes.json":
            nodes = []
            for name, address, model in DEVICES:
                run = RUNS.get(name)
                last = None if run is None else {
                    "start": _utc(run[1] - 30), "end": _utc(run[1]), "status": run[0],
                    "time": 30.0}
                # as oxidized-web's node_list_entry adds them
                extra = {"status": run[0], "time": _utc(run[1])} if run else {
                    "status": "never", "time": "never"}
                nodes.append({**extra, "name": name, "full_name": name, "ip": address,
                              "group": "default",
                              # Oxidized names its class (IOS) for a device
                              # that hasn't run yet; the files have only the
                              # list's name, ios: the one known difference
                              "model": run[2] if run else model, "last": last,
                              "vars": {}, "mtime": "unknown"})
            return httpx.Response(200, json=nodes)
        if p == "/node/version.json":
            node = request.url.params["node_full"]
            return httpx.Response(200, json=[{k: v for k, v in x.items() if k != "text"}
                                             for x in hist.get(node, [])])
        if p == "/node/version/view.json":
            # a list of lines, the last one without its line end if the
            # config has none, as oxidized-web 0.19 answers
            node, oid = request.url.params["node"], request.url.params["oid"]
            text = next(x["text"] for x in hist[node] if x["oid"] == oid)
            return httpx.Response(200, json=text.splitlines(True))
        if p.startswith("/node/fetch/"):
            node = p.rsplit("/", 1)[-1]
            if node not in hist:
                return httpx.Response(200, text="node not found")
            return httpx.Response(200, text=hist[node][0]["text"])
        raise AssertionError(f"unexpected request: {request.url}")
    return handler


@pytest.fixture()
def api(clean_env, monkeypatch, built):
    """The same history through Oxidized's web API, set up as a source."""
    import patchbay.web as web
    clean_env.setenv("OXIDIZED_URL", "http://oxidized.example.net:8888")
    make = lambda settings: httpx.Client(transport=httpx.MockTransport(api_handler()),  # noqa: E731
                                         base_url="http://oxidized.example.net:8888")
    monkeypatch.setattr(web, "_ox_client", make)
    monkeypatch.setattr(config_view, "ox_client", make)
    real = httpx.Client

    class Recording(real):         # the poll's own client
        def __init__(self, *a, **k):
            k["transport"] = httpx.MockTransport(api_handler())
            super().__init__(*a, **k)
    monkeypatch.setattr(httpx, "Client", Recording)
    return types.SimpleNamespace(make=make)


def _seed(path):
    from patchbay import db as pdb
    with pdb.connect(str(path)) as c:
        pdb.init(c)
        for name, ports in (("sw1", ("1/1/1", "1/1/2", "1/1/3", "1/1/4")),
                            ("sw2", ("1/0/1", "1/0/2"))):
            dev = pdb.upsert_device(c, name=name, source="librenms", role="switch", status="up")
            for p in ports:
                pdb.upsert_interface(c, device_id=dev, name=p)
        c.commit()


# --- the reader ---------------------------------------------------------------

def test_the_reader_answers_in_the_web_apis_shapes(engine):
    hist = _history()
    with config_repo.RepoReader() as r:
        nodes = r.nodes()
        assert [(n["name"], n["ip"], n["model"]) for n in nodes] == [
            ("sw1", "192.0.2.11", "IronWare"), ("sw2", "192.0.2.12", "Netgear"),
            ("sw3", "192.0.2.13", "ios"), ("sw4", "192.0.2.14", "IOS")]
        assert [n["last"] and (n["last"]["status"], n["last"]["end"]) for n in nodes] == [
            ("success", _utc(T0 + 20000)), ("success", _utc(T0 + 20100)), None,
            ("no_connection", _utc(T0 + 20200))]
        for node in ("sw1", "sw2", "sw4"):
            assert r.versions(node) == [{k: v for k, v in x.items() if k != "text"}
                                        for x in hist[node]]
            for i, v in enumerate(r.versions(node)):
                text = hist[node][i]["text"].replace("\r\n", "\n")
                assert r.version_text(node, v, i + 1) == text.rstrip("\n") + "\n"
        assert r.versions("sw3") == []
        assert r.current_text("sw1") == SW1_V2
        assert r.current_text("sw3") is None
    # the login fields of router.db never leave the reader
    assert "login-Pa55" not in repr(nodes) and "backup" not in repr(nodes)


def test_a_hand_written_router_db_beside_patchbays_config_is_never_read(engine):
    """#470: patchbay reads only a device list that it wrote. One that
    someone wrote by hand could have a password in any column."""
    (engine.configs / "router.db").write_text("login-Pa55\t192.0.2.10\tios\n")
    with config_repo.RepoReader() as r:
        with pytest.raises(config_repo.RepoProblem, match="isn't patchbay's") as e:
            r.nodes()
    assert "login-Pa55" not in str(e.value)


def test_a_device_without_a_run_on_file_hasnt_run_yet(engine):
    """The first runs after an upgrade, before the hook has written: as the
    web API says of a node that Oxidized hasn't run since it started."""
    for f in (engine.configs / "status").iterdir():
        f.unlink()
    with config_repo.RepoReader() as r:
        nodes = {n["name"]: n for n in r.nodes()}
    assert nodes["sw1"]["last"] is None
    row = config_view.ox_node_row(nodes["sw1"], set())
    assert (row["status"], row["time"]) == ("never", "never")


def test_an_engine_without_a_repository_yet_lists_its_devices(engine):
    import shutil
    shutil.rmtree(engine.configs / "repo")
    (engine.configs / "status" / "sw1").unlink()
    (engine.configs / "status" / "sw2").unlink()       # no device backed up yet
    with config_repo.RepoReader() as r:
        assert [n["name"] for n in r.nodes()] == ["sw1", "sw2", "sw3", "sw4"]
        assert r.versions("sw1") == [] and r.current_text("sw1") is None


@pytest.mark.parametrize("break_it", ["no repository", "no HEAD", "objects a file"])
def test_a_missing_repository_isnt_an_empty_history_once_devices_backed_up(engine, break_it):
    """A volume mix-up or a deleted repository must say so, not show every
    device without a config."""
    import shutil
    if break_it == "no repository":
        shutil.rmtree(engine.configs / "repo")
    elif break_it == "no HEAD":
        (engine.repo / "refs" / "heads" / "master").unlink()
        for f in ("packed-refs",):
            (engine.repo / f).unlink(missing_ok=True)
    else:
        shutil.rmtree(engine.repo / "objects")
        (engine.repo / "objects").write_text("")
    with config_repo.RepoReader() as r:
        assert len(r.nodes()) == 4                      # the device list still reads
        with pytest.raises(config_repo.RepoProblem, match="repository"):
            r.versions("sw1")
        with pytest.raises(config_repo.RepoProblem, match="repository"):
            r.current_text("sw1")


@pytest.mark.parametrize("end", ["\u00b2", "9" * 40, "999999999999", "-5", ""])
def test_a_status_file_that_doesnt_parse_costs_only_its_time(engine, end):
    (engine.configs / "status" / "sw1").write_text(f"1\tsw1\tsuccess\t{end}\tIronWare\n")
    with config_repo.RepoReader() as r:
        nodes = {n["name"]: n for n in r.nodes()}
    assert nodes["sw1"]["status"] == "success" and nodes["sw1"]["last"]["end"] is None
    assert nodes["sw2"]["time"] == _utc(T0 + 20100)


# --- a config is read with a limit --------------------------------------------

def _loose_path(repo: Path, oid: str) -> Path:
    return repo / "objects" / oid[:2] / oid[2:]


def _sw1_blob(repo: Path) -> str:
    r = Repo(str(repo))
    try:
        return r[r[r.refs[b"HEAD"]].tree][b"sw1"][1].decode()
    finally:
        r.close()


def _rewrite(path: Path, data: bytes) -> None:
    import zlib
    path.chmod(0o644)
    path.write_bytes(zlib.compress(data))


def test_a_config_past_the_limit_is_refused_before_it_is_inflated(engine):
    with config_repo.RepoReader(most=len(SW1_V2) - 1) as r:
        with pytest.raises(config_repo.RepoProblem, match="larger than patchbay reads"):
            r.current_text("sw1")
    with config_repo.RepoReader(most=len(SW1_V2)) as r:
        assert r.current_text("sw1") == SW1_V2
    # the poll reads more than a page does
    assert config_repo.BLOB_MAX > config_repo.PAGE_BLOB_MAX
    assert config_view.poll_reader(load_settings()).most == config_repo.BLOB_MAX
    assert config_view.ox_client(load_settings()).most == config_repo.PAGE_BLOB_MAX


@pytest.mark.parametrize("header, body", [
    (b"blob 10", b"x" * 100_000),           # understates: inflating stops past 10
    (b"blob 100", b"x" * 10),               # overstates: ends early
    (b"blob 99999999999999", b"x"),         # past the limit, refused unread
    (b"blob x", b"x"),
    (b"blob", b"x"),
])
def test_a_loose_object_that_lies_about_its_size_is_refused(engine, header, body):
    _rewrite(_loose_path(engine.repo, _sw1_blob(engine.repo)), header + b"\0" + body)
    with config_repo.RepoReader() as r:
        with pytest.raises(config_repo.RepoProblem) as e:
            r.current_text("sw1")
    assert "damaged" in str(e.value) or "larger than patchbay reads" in str(e.value)


def test_a_bomb_inflates_no_further_than_the_limit(engine, monkeypatch):
    """A small object whose header understates a huge content: what is
    inflated stays within a byte of the header's size. The commit and the
    tree are inflated first, each with a limit too."""
    import zlib
    seen: list[list[int]] = []          # bytes out, for each object
    real = zlib.decompressobj

    class Watch:
        def __init__(self):
            self.d = real()
            seen.append([])

        def decompress(self, data, max_length=0):
            assert max_length, "inflating without a limit"
            out = self.d.decompress(data, max_length)
            seen[-1].append(len(out))
            return out

        def __getattr__(self, name):
            return getattr(self.d, name)
    monkeypatch.setattr(config_repo, "zlib", types.SimpleNamespace(decompressobj=Watch))
    path = _loose_path(engine.repo, _sw1_blob(engine.repo))
    path.chmod(0o644)
    path.write_bytes(zlib.compress(b"blob 10\0" + b"\0" * 20_000_000, 9))
    assert path.stat().st_size < 100_000
    with config_repo.RepoReader() as r:
        with pytest.raises(config_repo.RepoProblem, match="longer than its header"):
            r.current_text("sw1")
    assert len(seen) == 3                       # the commit, the tree, the config
    assert sum(seen[-1]) <= 32 + 11


# --- commits and trees are read with a limit too ------------------------------

def _head_ids(repo: Path) -> tuple[str, str]:
    r = Repo(str(repo))
    try:
        head = r.refs[b"HEAD"]
        return head.decode(), r[head].tree.decode()
    finally:
        r.close()


@pytest.mark.parametrize("kind", ["COMMIT_MAX", "TREE_MAX"])
def test_a_commit_or_tree_past_its_limit_is_refused(engine, monkeypatch, kind):
    monkeypatch.setattr(config_repo, kind, 20)          # every commit and tree here is larger
    with config_repo.RepoReader() as r:
        for read in (lambda: r.versions("sw1"), lambda: r.current_text("sw1"),
                     lambda: r.version_text("sw1", {"oid": IDS[0]}, 1)):
            with pytest.raises(config_repo.RepoProblem, match="larger than patchbay reads"):
                read()
        assert len(r.nodes()) == 4                      # the device list still reads


@pytest.mark.parametrize("which", ["commit", "tree"])
def test_a_commit_or_tree_whose_header_understates_its_size_is_refused(engine, which):
    import zlib
    commit, tree = _head_ids(engine.repo)
    oid = commit if which == "commit" else tree
    path = _loose_path(engine.repo, oid)
    body = zlib.decompress(path.read_bytes()).partition(b"\0")[2]
    _rewrite(path, which.encode() + b" 10\0" + body + b"x" * 10_000_000)
    assert path.stat().st_size < 1_000_000
    with config_repo.RepoReader() as r:
        with pytest.raises(config_repo.RepoProblem, match="longer than its header"):
            r.versions("sw1")
        with pytest.raises(config_repo.RepoProblem, match="longer than its header"):
            r.current_text("sw1")


def test_an_object_of_the_wrong_kind_is_damage(engine):
    commit, tree = _head_ids(engine.repo)
    import zlib
    path = _loose_path(engine.repo, tree)
    body = zlib.decompress(path.read_bytes()).partition(b"\0")[2]
    _rewrite(path, b"blob %d\0" % len(body) + body)
    with config_repo.RepoReader() as r:
        with pytest.raises(config_repo.RepoProblem, match="damaged"):
            r.versions("sw1")


def test_a_walk_stops_at_its_cap_and_the_pages_say_so(engine, monkeypatch):
    """The newest WALK_MAX commits are read; the pages, and config_changes'
    truncated flag, say the history is longer."""
    import patchbay.web as web
    monkeypatch.setattr(config_repo, "WALK_MAX", 4)
    with config_repo.RepoReader() as r:
        # four commits read: 5, 4, 3, and 2, the parent that 3 is compared
        # with, so sw1's second version and never its first
        assert [v["oid"] for v in r.versions("sw1")] == [IDS[2]]
        assert [v["oid"] for v in r.versions("sw2")] == [IDS[4]]
        assert r.history_cut == config_repo.CUT_CAP
    with TestClient(web.app) as client:
        note = "history is longer than patchbay reads in one go"
        assert note in client.get("/configs").text
        assert note in client.get("/configs/sw1").text
    from patchbay import mcp_server
    assert mcp_server.config_changes(since_hours=24 * 7).truncated
    # a new commit extends the index, and the history is still cut
    build_repo(engine.repo, [("sw4", SW4_V1 + "\n", T0 + 30000, 0)])
    with config_repo.RepoReader() as r:
        assert len(r.versions("sw4")) == 2 and r.history_cut
    # with room for every commit, nothing is cut
    monkeypatch.setattr(config_repo, "WALK_MAX", 50_000)
    config_repo.forget_index()
    with config_repo.RepoReader() as r:
        assert [v["oid"] for v in r.versions("sw1")] == [IDS[2], IDS[0]]
        assert not r.history_cut
    with TestClient(web.app) as client:
        assert "history is longer" not in client.get("/configs").text


def _commit(repo: Repo, tree: bytes, parents: list[bytes], when: int,
            message: bytes = b"update\n") -> bytes:
    c = Commit()
    c.tree = tree
    c.parents = parents
    c.author = c.committer = AUTHOR
    c.author_time = c.commit_time = when
    c.author_timezone = c.commit_timezone = 0
    c.message = message
    repo.object_store.add_object(c)
    return c.id


def _counting(monkeypatch) -> list[bytes]:
    read: list[bytes] = []
    real = config_repo._object

    def counted(store, oid, *a, **kw):
        read.append(oid)
        return real(store, oid, *a, **kw)
    monkeypatch.setattr(config_repo, "_object", counted)
    return read


def test_a_walk_stops_at_a_merge_and_the_pages_say_so(engine, monkeypatch):
    """Oxidized's history is a line. A merge stops the walk there, and the
    commits behind it, on either side, aren't read."""
    import patchbay.web as web
    repo = Repo(str(engine.repo))
    head = repo.refs[b"HEAD"]
    tree = repo[head].tree
    # merges on merges: each joins the last one and an old commit
    tip = head
    for k in range(50):
        tip = _commit(repo, tree, [tip, IDS[k % 3].encode()], T0 + 50000 + k)
    repo.refs[b"refs/heads/master"] = tip
    repo.close()
    read = _counting(monkeypatch)
    with config_repo.RepoReader() as r:
        assert r.versions("sw1") == []          # the merge itself changes nothing
        assert r.history_cut == config_repo.CUT_MERGE
    assert len(read) <= 4                       # the merge, its first parent, a tree
    with TestClient(web.app) as client:
        assert "history has a merge" in client.get("/configs").text
        assert "history has a merge" in client.get("/configs/sw1").text
    from patchbay import mcp_server
    assert mcp_server.config_changes(since_hours=24 * 7).truncated


def test_a_commit_with_many_parents_reads_only_the_first(engine, monkeypatch):
    repo = Repo(str(engine.repo))
    head = repo.refs[b"HEAD"]
    tree = repo[head].tree
    many = [head] + [IDS[k % 5].encode() for k in range(5000)]
    tip = _commit(repo, tree, many, T0 + 50000)
    repo.refs[b"refs/heads/master"] = tip
    repo.close()
    read = _counting(monkeypatch)
    with config_repo.RepoReader() as r:
        assert r.versions("sw1") == [] and r.history_cut == config_repo.CUT_MERGE
    assert len(read) <= 4


def test_a_merge_after_the_index_stops_the_next_walk(engine):
    with config_repo.RepoReader() as r:
        assert len(r.versions("sw1")) == 2 and not r.history_cut
    repo = Repo(str(engine.repo))
    head = repo.refs[b"HEAD"]
    tip = _commit(repo, repo[head].tree, [head, IDS[0].encode()], T0 + 50000)
    repo.refs[b"refs/heads/master"] = tip
    repo.close()
    with config_repo.RepoReader() as r:
        assert r.versions("sw1") == [] and r.history_cut == config_repo.CUT_MERGE


def test_a_huge_commit_message_is_cut_before_the_index(engine):
    repo = Repo(str(engine.repo))
    head = repo.refs[b"HEAD"]
    files = {n.decode(): sha for n, _, sha in repo[repo[head].tree].iteritems()}
    blob = Blob.from_string(SW1_V2.encode() + b"! one more line\n")
    repo.object_store.add_object(blob)
    tree = Tree()
    for name, sha in {**files, "sw1": blob.id}.items():
        tree.add(name.encode(), 0o100644, sha)
    repo.object_store.add_object(tree)
    tip = _commit(repo, tree.id, [head], T0 + 50000, b"x" * 900_000 + b"\n")
    repo.refs[b"refs/heads/master"] = tip
    repo.close()
    with config_repo.RepoReader() as r:
        newest = r.versions("sw1")[0]
    assert newest["oid"] == tip.decode()
    assert len(newest["message"]) == config_repo.MESSAGE_MAX


def test_a_walk_stops_when_it_has_read_its_objects_or_bytes(engine, monkeypatch):
    for limit, value in (("WALK_OBJECTS", 5), ("WALK_BYTES", 600)):
        config_repo.forget_index()
        with monkeypatch.context() as m:
            m.setattr(config_repo, limit, value)
            with config_repo.RepoReader() as r:
                got = r.versions("sw2")
                assert r.history_cut == config_repo.CUT_CAP, limit
        assert len(got) < 2


def test_a_version_the_repository_hasnt_got_is_no_such_version(engine):
    with config_repo.RepoReader() as r:
        with pytest.raises(config_repo.RepoProblem, match="no such version"):
            r.version_text("sw1", {"oid": "0" * 40}, 1)


def _git(*args):
    import shutil
    if not shutil.which("git"):
        pytest.skip("needs git to pack a repository")
    subprocess.run(["git", *args], check=True, capture_output=True)


def test_a_packed_repository_reads_the_same_with_its_deltas(engine):
    """After a `git gc`, the objects are packed, most configs as deltas."""
    with config_repo.RepoReader() as r:
        before = {n: [(v, r.version_text(n, v, 1)) for v in r.versions(n)]
                  for n in ("sw1", "sw2", "sw4")}
        current = r.current_text("sw1")
    config_repo.forget_index()
    _git("-C", str(engine.repo), "repack", "-adf", "--window=50", "--depth=50")
    _git("-C", str(engine.repo), "prune-packed")
    assert not any(p.is_file() for d in (engine.repo / "objects").iterdir()
                   if len(d.name) == 2 for p in d.iterdir())
    verify = subprocess.run(["git", "-C", str(engine.repo), "verify-pack", "-v",
                             *map(str, (engine.repo / "objects" / "pack").glob("*.idx"))],
                            capture_output=True, text=True, check=True).stdout
    assert any(len(line.split()) > 5 for line in verify.splitlines())   # deltas
    with config_repo.RepoReader() as r:
        # the commits and the trees are packed too, and read the same
        after = {n: [(v, r.version_text(n, v, 1)) for v in r.versions(n)]
                 for n in ("sw1", "sw2", "sw4")}
        assert r.current_text("sw1") == current
    assert after == before
    with config_repo.RepoReader(most=100) as r:
        with pytest.raises(config_repo.RepoProblem, match="larger than patchbay reads"):
            r.current_text("sw1")


def _pack_entry(kind: int, size: int, payload: bytes, extra: bytes = b"") -> bytes:
    """One pack entry: the type and size header, then `extra` (a delta's
    base), then the payload, compressed."""
    import zlib
    b = (kind << 4) | (size & 0x0F)
    size >>= 4
    head = bytearray()
    while size:
        head.append(b | 0x80)
        b, size = size & 0x7F, size >> 7
    head.append(b)
    return bytes(head) + extra + zlib.compress(payload)


@pytest.mark.parametrize("size, payload, says", [
    (10, b"x" * 100_000, "longer than its header"),
    (100, b"x" * 10, "shorter than its header"),
    (10**12, b"x", None),
])
def test_a_packed_object_that_lies_about_its_size_is_refused(tmp_path, size, payload, says):
    pack = tmp_path / "p.pack"
    pack.write_bytes(b"PACK\0\0\0\2\0\0\0\1" + _pack_entry(3, size, payload))
    if says is None:
        with pytest.raises(config_repo._TooLarge):
            config_repo._packed(None, str(pack), 12, 1000, 0, config_repo._Budget(1000))
    else:
        with pytest.raises(config_repo._Damaged, match=says):
            config_repo._packed(None, str(pack), 12, 1_000_000, 0, config_repo._Budget(1_000_000))


def _chain(tmp_path, links: int, size: int) -> tuple[Path, int]:
    """A pack whose last object is a chain of `links` deltas (OFS_DELTA),
    each the full size, over one base: each fits the limit alone."""
    base = b"a" * size
    body = bytearray(b"PACK\0\0\0\2" + (links + 1).to_bytes(4, "big"))
    at = len(body)
    body += _pack_entry(3, size, base)
    for _ in range(links):
        # insert the whole text again: as long as what it makes
        ops = b"".join(bytes([min(127, size - k)]) + base[k:k + 127] for k in range(0, size, 127))
        delta = _delta(size, size, ops)
        here = len(body)
        back, enc = here - at, bytearray()
        enc.append(back & 0x7F)
        back >>= 7
        while back:
            back -= 1
            enc.insert(0, 0x80 | (back & 0x7F))
            back >>= 7
        body += _pack_entry(6, len(delta), delta, bytes(enc))
        at = here
    pack = tmp_path / "chain.pack"
    pack.write_bytes(bytes(body))
    return pack, at


def test_a_chain_of_deltas_inflates_no_more_than_its_budget(tmp_path):
    """Each delta fits the limit, but a read holds each one while it reads its
    base: one budget for the whole read keeps that bounded."""
    size = 1000
    pack, last = _chain(tmp_path, 1, size)
    kind, data = config_repo._packed(None, str(pack), last, size + 64, 0,
                                     config_repo._Budget(size + 64))
    assert (kind, data) == (3, b"a" * size)
    pack, last = _chain(tmp_path, 5, size)
    with pytest.raises(config_repo._TooLarge):
        config_repo._packed(None, str(pack), last, size + 64, 0, config_repo._Budget(size + 64))
    # deeper than git makes, even within the budget
    pack, last = _chain(tmp_path, config_repo.DELTA_DEPTH + 1, 10)
    with pytest.raises(config_repo._Damaged, match="too deep"):
        config_repo._packed(None, str(pack), last, 10**6, 0, config_repo._Budget(10**6))


def _delta(src: int, dst: int, ops: bytes) -> bytes:
    def v(n):
        out = bytearray()
        while True:
            b, n = n & 0x7F, n >> 7
            out.append(b | (0x80 if n else 0))
            if not n:
                return bytes(out)
    return v(src) + v(dst) + ops


def test_a_delta_never_grows_past_what_it_says_or_the_limit():
    base = b"abcdefgh"
    copy_all = bytes([0x80 | 0x10, 8])           # copy 8 bytes from offset 0
    assert config_repo._apply_delta(base, _delta(8, 11, copy_all + b"\x03xyz"), 100) == \
        base + b"xyz"
    with pytest.raises(config_repo._TooLarge):
        config_repo._apply_delta(base, _delta(8, 10**9, copy_all * 1000), 1000)
    for bad in (_delta(8, 8, copy_all * 2),          # more than it says
                _delta(8, 16, copy_all),             # less than it says
                _delta(7, 8, copy_all),              # another base
                _delta(8, 8, bytes([0x80 | 0x01 | 0x10, 4, 8])),   # past the base's end
                _delta(8, 3, b"\x05ab"),             # an insert past the delta's end
                _delta(8, 1, b"\x00")):
        with pytest.raises(config_repo._Damaged):
            config_repo._apply_delta(base, bad, 100)


def test_a_new_commit_extends_the_index_and_a_rewrite_rebuilds_it(engine):
    with config_repo.RepoReader() as r:
        assert len(r.versions("sw1")) == 2
    new = build_repo(engine.repo, [("sw1", SW1_V1, T0 + 30000, 0)])
    with config_repo.RepoReader() as r:
        assert [v["oid"] for v in r.versions("sw1")][:1] == new
        assert len(r.versions("sw1")) == 3 and len(r.versions("sw2")) == 2
    # set back to an older commit: the newer versions are gone
    with config_repo.RepoReader() as r:
        before = [v["oid"] for v in r.versions("sw1")]
    repo = Repo(str(engine.repo))
    repo.refs[b"refs/heads/master"] = IDS[1].encode()
    repo.close()
    with config_repo.RepoReader() as r:
        assert [v["oid"] for v in r.versions("sw1")] == [IDS[0]] != before
    # history rewritten: a new repository with one commit
    import shutil
    shutil.rmtree(engine.repo)
    only = build_repo(engine.repo, [("sw2", SW2_V2, T0 + 40000, 0)])
    with config_repo.RepoReader() as r:
        assert r.versions("sw1") == []
        assert [v["oid"] for v in r.versions("sw2")] == only


def test_a_damaged_repository_is_a_problem_that_names_no_secret(engine):
    obj = next(p for p in (engine.repo / "objects").rglob("*") if p.is_file())
    for p in (engine.repo / "objects").rglob("*"):
        if p.is_file():
            p.chmod(0o644)
            p.write_bytes(b"not an object")
    with config_repo.RepoReader() as r:
        with pytest.raises(config_repo.RepoProblem) as e:
            r.versions("sw1")
    assert "repository" in str(e.value) and str(obj) not in str(e.value)
    assert config_view.ox_problem(e.value) == str(e.value)


def test_an_unreachable_folder_is_a_problem(engine, tmp_path):
    with config_repo.RepoReader(str(tmp_path / "gone")) as r:
        with pytest.raises(config_repo.RepoProblem, match="isn't there"):
            r.nodes()


@pytest.mark.parametrize("oid", ["", "HEAD", "../config", "0" * 39, "z" * 40])
def test_a_version_must_be_a_commit_id(engine, oid):
    with config_repo.RepoReader() as r:
        with pytest.raises(config_repo.RepoProblem):
            r.version_text("sw1", {"oid": oid}, 1)


def test_a_version_of_another_node_has_no_text(engine):
    with config_repo.RepoReader() as r:
        with pytest.raises(config_repo.RepoProblem):
            r.version_text("sw3", {"oid": IDS[0]}, 1)


# --- which reader -------------------------------------------------------------

def test_patchbay_reads_the_files_only_when_it_writes_the_engines_config(engine, tmp_path):
    assert cb.reads_repo(load_settings())
    assert isinstance(config_view.ox_client(load_settings()), config_repo.RepoReader)
    # not written yet: whatever config the engine has may have a listener
    (engine.configs / "config").unlink()
    assert not cb.reads_repo(load_settings())
    # a hand-written config keeps its listener, and patchbay its web API
    (engine.configs / "config").write_text("rest: 0.0.0.0:8888\n")
    settings = load_settings()
    assert not cb.reads_repo(settings)
    assert isinstance(config_view.ox_client(settings), config_view.ApiReader)
    assert isinstance(config_view.poll_reader(settings), config_view.ApiReader)
    # a folder that patchbay can't reach
    (engine.configs / "config").write_text(cb.CONFIG_TEXT)
    assert not cb.reads_repo(load_settings(), str(tmp_path / "gone"))


def test_an_oxidized_that_you_run_is_read_through_its_web_api(clean_env):
    clean_env.setenv("OXIDIZED_URL", "http://oxidized.example.net:8888")
    settings = load_settings()
    assert not cb.reads_repo(settings)
    assert isinstance(config_view.ox_client(settings), config_view.ApiReader)


def test_the_config_that_patchbay_writes_turns_the_listener_off_and_names_the_hook():
    text = cb.CONFIG_TEXT
    web = text[text.index("oxidized-web:"):text.index("hooks:")]
    assert "load: false" in web and "listen" not in web and "8888" not in text
    assert "cmd: /usr/local/lib/patchbay/status.sh" in text
    assert "events: [node_success, node_fail]" in text
    assert 'repo: "/home/oxidized/.config/oxidized/repo/configs.git"' in text
    assert config_repo.REPO == os.path.join("repo", "configs.git")
    dockerfile = (IMAGE / "Dockerfile").read_text()
    assert "COPY status.sh /usr/local/lib/patchbay/status.sh" in dockerfile
    assert os.access(IMAGE / "status.sh", os.X_OK)


def _run_hook(tmp_path, **env):
    script = (IMAGE / "status.sh").read_text().replace(
        "dir=/home/oxidized/.config/oxidized/status", f"dir={tmp_path}/status")
    path = tmp_path / "status.sh"
    path.write_text(script)
    return subprocess.run(["sh", str(path)], env=env, capture_output=True, timeout=10)


def test_the_hook_writes_what_the_reader_reads(tmp_path):
    done = _run_hook(tmp_path, OX_EVENT="node_fail", OX_NODE_NAME="sw1", OX_JOB_STATUS="no_connection",
                     OX_NODE_MODEL="IronWare")
    assert done.returncode == 0 and not done.stdout and not done.stderr
    _run_hook(tmp_path, OX_EVENT="node_success", OX_NODE_NAME="2001:db8::2", OX_JOB_STATUS="success",
              OX_NODE_MODEL="IOS")
    folder = os.open(tmp_path, os.O_RDONLY)
    try:
        runs = config_repo._status(folder)
    finally:
        os.close(folder)
    assert runs["sw1"][0] == "no_connection" and runs["sw1"][2] == "IronWare"
    assert runs["2001:db8::2"][0] == "success"
    assert isinstance(runs["sw1"][1], int)
    assert not [p for p in (tmp_path / "status").iterdir() if p.name.startswith(".")]


@pytest.mark.parametrize("env", [
    {"OX_EVENT": "node_success", "OX_NODE_NAME": "../x", "OX_JOB_STATUS": "success"},
    {"OX_EVENT": "node_success", "OX_NODE_NAME": ".hidden", "OX_JOB_STATUS": "success"},
    {"OX_EVENT": "node_success", "OX_NODE_NAME": "", "OX_JOB_STATUS": "success"},
    {"OX_EVENT": "post_store", "OX_NODE_NAME": "sw1", "OX_JOB_STATUS": "success"},
])
def test_the_hook_writes_nothing_for_a_name_or_event_it_doesnt_know(tmp_path, env):
    assert _run_hook(tmp_path, **env).returncode == 0
    assert not (tmp_path / "status").exists() or not list((tmp_path / "status").iterdir())
    assert not (tmp_path / "x").exists()


# --- every surface shows the same, from either side ---------------------------

def _diff(a: str, b: str) -> str:
    import difflib
    return "\n".join(difflib.unified_diff(a.splitlines(), b.splitlines(), "api", "repo",
                                           lineterm="", n=1))


def _pages(client):
    paths = ["/configs", "/configs/sw1", "/configs/sw2", "/configs/sw4",
             "/configs/sw1?v=current", "/configs/sw2?v=current",
             f"/configs/sw1?v={IDS[2]}", f"/configs/sw1?v={IDS[2]}&prev={IDS[0]}",
             f"/configs/sw2?v={IDS[4]}&prev={IDS[1]}", f"/configs/sw2?v={IDS[1]}",
             f"/configs/sw4?v={IDS[3]}", "/configs/sw4?v=current", "/configs/nope"]
    out = {}
    for p in paths:
        r = client.get(p)
        out[p] = (r.status_code, r.text)
    return out


def test_the_configs_pages_show_the_same_from_the_repository_and_the_api(
        engine, api, monkeypatch, clean_env, tmp_path):
    import patchbay.web as web
    _seed(tmp_path / "test.db")
    client = TestClient(web.app)
    from_api = _pages(client)
    # the same install with the managed engine instead of the source
    clean_env.delenv("OXIDIZED_URL")
    monkeypatch.setattr(web, "_ox_client", _real_ox_client)
    monkeypatch.setattr(config_view, "ox_client", _real_ox_client)
    config_view.forget_ox_names()
    config_view.forget_ox_texts()
    assert cb.reads_repo(load_settings())
    # the managed engine's files also say why a run failed, and where to fix
    # it (#682, tests/test_backup_state.py); the rest is the same
    monkeypatch.setattr(web.backup_state, "read", lambda *a, **k: None)
    from_repo = _pages(client)
    assert from_repo.keys() == from_api.keys()
    for p in from_api:
        assert from_repo[p] == from_api[p], _diff(from_api[p][1], from_repo[p][1])
    # the redaction is the same, and no secret shows
    for status, body in from_repo.values():
        for s in SECRETS:
            assert s not in body
    assert from_repo["/configs/sw1?v=current"][0] == 200
    assert "redacted" in from_repo["/configs/sw1?v=current"][1]
    assert "vlan 30 name cams by port" in from_repo["/configs/sw1?v=current"][1]
    assert from_repo["/configs/nope"][0] == 404


_real_ox_client = config_view.ox_client


def _poll_rows(path):
    with db.connect(str(path)) as c:
        return {t: sorted(tuple(r) for r in c.execute(f"SELECT {cols} FROM {t}"))
                for t, cols in (("port_vlans", "device, interface, vid, tagged, source"),
                                ("port_roles", "device, interface, role, detail, source"),
                                ("device_vlans", "device, vid, source"),
                                ("vlans", "vid, name, source"),
                                ("config_backups", "device, source, node, backed_up_at"))}


def test_the_vlan_parsing_stores_the_same_from_the_repository_and_the_api(
        engine, api, monkeypatch, clean_env, tmp_path):
    from patchbay.collectors.oxidized import OxidizedCollector
    a, b = tmp_path / "a.db", tmp_path / "b.db"
    for path in (a, b):
        _seed(path)
    with db.connect(str(a)) as c:
        said_api = OxidizedCollector().collect(load_settings(), c)
        c.commit()
    clean_env.delenv("OXIDIZED_URL")
    settings = load_settings()
    assert cb.reads_repo(settings) and settings.oxidized_url == LINK["address"]
    with db.connect(str(b)) as c:
        said_repo = OxidizedCollector().collect(settings, c)
        c.commit()
    assert said_repo == said_api
    rows = _poll_rows(b)
    assert rows == _poll_rows(a)
    assert ("sw1", "ethernet1/1/3", 30, 0, "oxidized") in rows["port_vlans"]
    assert ("sw2", "1/0/1", 24, 0, "oxidized") in rows["port_vlans"]
    assert ("sw1", "oxidized", "sw1", float(T0 + 20000)) in rows["config_backups"]


def _mcp(device=None):
    from patchbay import mcp_server
    out = {"changes": mcp_server.config_changes(since_hours=24 * 7).model_dump(),
           "sw1": mcp_server.config_changes(device="sw1", since_hours=24 * 7).model_dump()}
    for k in ("changes", "sw1"):
        out[k].pop("since")         # the call's own clock
    for oid in (IDS[2], IDS[4], IDS[0]):
        node = "sw1" if oid in (IDS[0], IDS[2]) else "sw2"
        out[oid] = mcp_server.config_diff(device=node, revision=oid).model_dump()
    return out


def test_the_mcp_config_tools_answer_the_same_from_the_repository_and_the_api(
        engine, api, monkeypatch, clean_env, tmp_path):
    _seed(tmp_path / "test.db")
    clean_env.setenv("PATCHBAY_MCP_CONFIG_DIFFS", "on")
    from_api = _mcp()
    assert from_api["changes"]["oxidized"] == "ok"
    assert from_api[IDS[2]]["found"] and from_api[IDS[2]]["diff"]
    clean_env.delenv("OXIDIZED_URL")
    monkeypatch.setattr(config_view, "ox_client", _real_ox_client)
    config_view.forget_ox_names()
    config_view.forget_ox_texts()
    from_repo = _mcp()
    assert from_repo == from_api, _diff(json.dumps(from_api, indent=1, sort_keys=True),
                                        json.dumps(from_repo, indent=1, sort_keys=True))
    assert from_repo[IDS[2]]["found"] and from_repo[IDS[2]]["diff"]
    text = json.dumps(from_repo)
    for s in SECRETS:
        assert s not in text


def test_the_snapshot_shows_the_same_configs_from_the_repository_and_the_api(
        engine, api, monkeypatch, clean_env, tmp_path):
    import re
    from patchbay import snapshot
    import patchbay.web as web
    _seed(tmp_path / "test.db")

    def configs() -> str:
        html = snapshot.generate(load_settings())
        assert "Oxidized configs unavailable" not in html
        return html[html.index("<h2>Device configs (redacted)</h2>"):]
    from_api = configs()
    clean_env.delenv("OXIDIZED_URL")
    monkeypatch.setattr(web, "_ox_client", _real_ox_client)
    from_repo = configs()
    # the section ends where the snapshot's generation time may follow
    cut = lambda t: re.split(r"<footer|<script", t)[0]  # noqa: E731
    assert cut(from_repo) == cut(from_api)
    assert "vlan 30 name cams by port" in from_repo and "hostname sw4" not in from_repo
    for s in SECRETS:
        assert s not in from_repo


def test_ops_engine_health_reads_the_nodes_from_the_files(engine):
    found = stack_health._config_backup(load_settings(), T0 + 30000)
    assert found["version"] is None
    assert found["last_work"] == T0 + 20100
    assert found["parts"] == [{"name": "Nodes", "state": "warn",
                               "text": "2 of 4 backed up, 2 without a good backup"}] \
        or found["parts"][0]["state"] == "warn"
    assert found["problems"] == ["2 of 4 devices have no good backup (see Configs for which)"]
    (engine.configs / "router.db").chmod(0)
    try:
        found = stack_health._config_backup(load_settings(), T0 + 30000)
    finally:
        (engine.configs / "router.db").chmod(0o644)
    assert found["parts"][0]["state"] == "fail"
    assert found["problems"] == ["patchbay can't read the config backup engine's device list "
                                 "(Permission denied)"]


# --- patchbay never writes to the repository ---------------------------------

def _tree(root: Path) -> dict:
    out = {}
    for d, dirs, files in os.walk(root):
        for name in dirs + files:
            p = Path(d) / name
            st = os.lstat(p)
            out[str(p)] = (st.st_mode, st.st_size, st.st_mtime_ns,
                           hashlib.sha256(p.read_bytes()).hexdigest()
                           if stat.S_ISREG(st.st_mode) else None)
    st = os.lstat(root)
    out[str(root)] = (st.st_mode, st.st_mtime_ns)
    return out


def _lock(root: Path, on: bool) -> None:
    for d, dirs, files in os.walk(root):
        for name in files:
            p = Path(d) / name
            p.chmod(p.stat().st_mode & ~0o222 if on else p.stat().st_mode | 0o200)
        Path(d).chmod(Path(d).stat().st_mode & ~0o222 if on else Path(d).stat().st_mode | 0o200)


def test_reading_never_writes_to_the_engines_folder(engine, tmp_path, monkeypatch):
    """Every read, from every surface, on a folder and repository that nobody
    may write: each file and folder stays as it was, to the nanosecond."""
    import patchbay.web as web
    from patchbay.collectors.oxidized import OxidizedCollector
    _seed(tmp_path / "test.db")
    _lock(engine.configs, True)
    try:
        before = _tree(engine.configs)
        with config_repo.RepoReader() as r:
            for n in r.nodes():
                for i, v in enumerate(r.versions(n["name"])):
                    r.version_text(n["name"], v, i + 1)
                r.current_text(n["name"])
        config_repo.forget_index()
        client = TestClient(web.app)
        for p, (status, _) in _pages(client).items():
            assert status in (200, 404), p
        with db.connect(str(tmp_path / "test.db")) as c:
            OxidizedCollector().collect(load_settings(), c)
            c.commit()
        stack_health._config_backup(load_settings(), T0)
        assert _tree(engine.configs) == before
    finally:
        _lock(engine.configs, False)
