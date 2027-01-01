"""patchbay is permanently read-only (CONTRIBUTING.md, AGENTS.md): nothing it
runs may change a network device. These tests hold the built-in collectors
to that.

- Each HTTP collector polls a recording `httpx.MockTransport`: every request
  must be a GET to a path on that collector's list, except UniFi's session
  login, the one POST a source needs before it answers a read. OPNsense's
  `search*` endpoints also accept POST, but patchbay sends them GET.
- Each also polls a fake that refuses every request (403, then 404), so
  the error branches send under the same recorder.
- A source scan finds every call of a write verb in the package, every
  import of a raw network or process module, and any `getattr` with a
  computed name, so a request on a branch the fakes don't reach can't slip
  past either. Each one found must be on a list with its reason.
- The vSphere collector talks SOAP through pyVmomi, not httpx: its calls of
  vCenter methods must stay on a list of reads.

patchbay never changes a network device. The setting "Pin LibreNMS devices
to their DNS addresses", the Ops Sync requests, and `patchbay pin-ips
--apply` (#304, #307, #309) set one LibreNMS device setting, `overwrite_ip`,
the way `/ops/rediscover` asks LibreNMS to act. It is the one PATCH in the
package, and the tests at the end keep it narrow: only the poll's pin step,
while the mode isn't off, the two Ops pin requests, and the CLI command reach
it, never a collector, another page, or the MCP server, and it sends that one
field.

A new endpoint means a new list entry here, in the same change, where a
reviewer sees it.
"""

from __future__ import annotations

import ast
import re
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest

from patchbay import db as pdb
from patchbay.config import load_settings

SRC = Path(__file__).resolve().parents[1] / "src" / "patchbay"

# --- what each collector sends ----------------------------------------------

# every path each collector may request, matched whole
PATHS = {
    "opnsense": r"/api/(core/firmware/info|interfaces/overview/export"
                r"|routes/gateway/status|wireguard/service/show"
                r"|openvpn/service/searchSessions|ipsec/sessions/searchPhase1"
                r"|diagnostics/interface/(get_arp|getArp|get_ndp|getNdp|get_routes)"
                r"|dhcpv4/leases/searchLease|dnsmasq/leases/search"
                r"|core/backup/download/this)",
    "pfsense": r"/api/v2/(status/(interfaces|gateways|openvpn/(servers|clients)|ipsec/sas"
               r"|dhcp_server/leases)|interfaces|services/dhcp_servers"
               r"|system/(version|hostname)|routing/gateway/default|diagnostics/arp_table)",
    # the first three find out which kind of controller it is (#686)
    "unifi": r"/|/api/login|/api/auth/login"
             r"|(/proxy/network)?/api/(self/sites|s/default/stat/(device|sta))",
    "omada": r"/api/info"
             r"|/openapi/authorize/token"
             r"|/openapi/v[123]/[^/]+/(?:system/setting/controller-status|sites)"
             r"|/openapi/v1/[^/]+/sites/[^/]+/devices/all"
             r"|/openapi/v1/[^/]+/sites/[^/]+/(?:switches/ports/overview|clients)"
             r"|/openapi/v3/[^/]+/sites/[^/]+/lan-networks"
             r"|/openapi/v1/[^/]+/sites/[^/]+/lan-networks/[^/]+"
             r"|/openapi/v2/[^/]+/sites/[^/]+/lan-profiles"
             r"|/openapi/v1/[^/]+/sites/[^/]+/wireless-network/(?:wlans|ssids(?:/[^/]+)?)"
             r"|/openapi/v2/[^/]+/sites/[^/]+/wireless-network/ssids"
             r"|/openapi/v1/[^/]+/sites/[^/]+/switches/(?:es/)?[^/]+/"
             r"(?:lldp-neighbors|network-overview|general-config)"
             r"|/openapi/v2/[^/]+/sites/[^/]+/topology"
             r"|/openapi/v2/[^/]+/sites/[^/]+/topology/devices/[^/]+/clients"
             r"|/openapi/v2/[^/]+/sites/[^/]+/devices/[^/]+/device-link-topology"
             r"|/openapi/v1/[^/]+/sites/[^/]+/aps/[^/]+/"
             r"(?:ports|wired-uplink|general-config|radio-config|vlan|port-vlans)",
    "librenms": r"/api/v0/(devices|devices/\d+/ports|ports/\d+"
                r"|resources/(links|vlans|fdb|ip/addresses))",
    "phpipam": r"/api/app/(vlan/|subnets/|subnets/\d+/addresses/)",
    "oxidized": r"/(nodes\.json|node/fetch/[^/]+)",
}

# the only request that isn't a GET: a session login changes nothing on
# the controller, and the reads after it need its cookie
NOT_GET = {("unifi", "POST", "/api/login"), ("unifi", "POST", "/api/auth/login"),
           ("omada", "POST", "/openapi/authorize/token")}

ENV = {
    "opnsense": {"OPNSENSE_HOST": "https://fw1.example.net",
                 "OPNSENSE_API_KEY": "k", "OPNSENSE_API_SECRET": "s"},
    "pfsense": {"PFSENSE_HOST": "https://fw2.example.net", "PFSENSE_API_KEY": "k"},
    "unifi": {"UNIFI_URL": "https://unifi.example.net:8443",
              "UNIFI_USER": "u", "UNIFI_PASS": "p"},
    "omada": {"OMADA_URL": "https://omada.example.net",
              "OMADA_CLIENT_ID": "id", "OMADA_CLIENT_SECRET": "secret"},
    "librenms": {"LIBRENMS_URL": "http://librenms.example.net",
                 "LIBRENMS_TOKEN": "t", "PATCHBAY_LIBRENMS_DISCARDS": "1"},
    "phpipam": {"IPAM_URL": "https://ipam.example.net/api",
                "IPAM_APP_ID": "app", "IPAM_TOKEN": "t"},
    "oxidized": {"OXIDIZED_URL": "http://oxidized.example.net:8888"},
}

_LEASE = {"mac": "02:00:00:00:05:{:02x}", "address": "192.0.2.{}",
          "type": "dynamic", "state": "active"}


def _answer(name: str, request: httpx.Request) -> httpx.Response:
    """A small answer in the shape each source gives, deep enough that every
    fetch the collector makes runs: lease paging, the LibreNMS statistics
    call, Oxidized's per-node fetch."""
    path, query = request.url.path, request.url.params
    if name == "opnsense":
        if path.endswith("searchLease"):
            n = 500 if query.get("current") == "1" else 1
            return httpx.Response(200, json={"rows": [
                {k: v.format(i % 250) for k, v in _LEASE.items()}
                for i in range(n)]})
        if path.endswith("download/this"):
            return httpx.Response(200, text="<opnsense><version>1</version></opnsense>")
        if path.endswith("overview/export"):
            return httpx.Response(200, json=[
                {"device": "igc0", "status": "up", "enabled": True}])
        if path.endswith("get_arp"):
            return httpx.Response(200, json=[
                {"mac": "02:00:00:00:06:01", "ip": "192.0.2.60"}])
        if path.endswith("get_ndp"):
            return httpx.Response(200, json=[
                {"mac": "02:00:00:00:06:01", "ip": "2001:db8::60", "intf": "igc0"}])
        return httpx.Response(200, json={"rows": [], "items": []})
    if name == "unifi":
        return httpx.Response(200, json={"meta": {"rc": "ok"}, "data": []})
    if name == "omada":
        def grid(rows):
            return httpx.Response(200, json={"errorCode": 0, "result": {
                "data": rows, "totalRows": len(rows)}})
        if path.endswith("/api/info"):
            return httpx.Response(200, json={"errorCode": 0, "result": {
                "omadacId": "oma1", "controllerVer": "6.3.0"}})
        if path.endswith("/openapi/authorize/token"):
            return httpx.Response(200, json={"errorCode": 0, "result": {
                "accessToken": "token"}})
        if path.endswith("/sites"):
            return grid([{"siteId": "Default", "name": "Default"}])
        if path.endswith("/devices/all"):
            return httpx.Response(200, json={"errorCode": 0, "result": [{
                "mac": "02-00-00-00-00-01", "name": "ap1", "type": "ap",
                "model": "EAP225", "firmwareVersion": "1", "ip": "192.0.2.10",
                "status": 1, "uptime": "1day(s) 2h"}]})
        if path.endswith("/switches/ports/overview"):
            return grid([{"port": 1, "portName": "Port1",
                          "switchMac": "02-00-00-00-00-02",
                          "portStatus": {"linkStatus": 1, "linkSpeed": 3,
                                         "tx": 100, "rx": 200},
                          "disable": False}])
        if "/topology/devices/" in path and path.endswith("/clients"):
            return httpx.Response(200, json={"errorCode": 0, "result": []})
        if path.endswith("/topology"):
            return httpx.Response(200, json={"errorCode": 0, "result": {
                "topologyNodes": [], "topologyEdges": []}})
        if path.endswith("/clients"):
            return grid([{"mac": "02-00-00-00-00-03", "name": "client1",
                          "hostName": "client1", "ip": "192.0.2.20",
                          "wireless": True, "apName": "ap1",
                          "apMac": "02-00-00-00-00-01", "ssid": "wifi",
                          "vid": 10}])
        if path.endswith("/lan-networks"):
            return grid([{"id": "n1", "name": "Default", "vlan": 1}])
        if "/lan-networks/" in path:
            return httpx.Response(200, json={"errorCode": 0, "result": {
                "id": "n1", "name": "Default", "vlan": 1}})
        if path.endswith("/lan-profiles"):
            return grid([{"id": "p1", "name": "All", "nativeNetworkId": "n1"}])
        if path.endswith("/wireless-network/wlans"):
            return httpx.Response(200, json={"errorCode": 0, "result": [
                {"wlanId": "w1", "name": "Default"}]})
        if path.endswith("/wireless-network/ssids"):
            return httpx.Response(200, json={"errorCode": 0, "result": [
                {"wlanId": "w1", "ssidList": [
                    {"ssidId": "s1", "ssidName": "wifi"}]}]})
        if "/wireless-network/ssids/" in path:
            return httpx.Response(200, json={"errorCode": 0, "result": {
                "ssidId": "s1", "name": "wifi", "vlanEnable": True,
                "pskSetting": {"securityKey": "secret"}}})
        if "/switches/es/" in path and path.endswith("/network-overview"):
            return httpx.Response(200, json={"errorCode": 0, "result": [{
                "vlan": 1, "name": "Default", "nativePorts": [1],
                "untaggedPorts": [1], "taggedPorts": []}]})
        if path.endswith("/general-config"):
            return httpx.Response(200, json={"errorCode": 0, "result": {
                "name": "cfg"}})
        if path.endswith("/radio-config"):
            return httpx.Response(200, json={"errorCode": 0, "result": {
                "radioSetting2g": {"radioEnable": True}}})
        if path.endswith("/vlan"):
            return httpx.Response(200, json={"errorCode": 0, "result": {"mode": 0}})
        if "/aps/" in path and path.endswith("/ports"):
            return httpx.Response(200, json={"errorCode": 0, "result": [
                {"lanPort": "ETH1", "name": "ETH1", "status": True,
                 "linkStatus": 1, "linkSpeed": 3}]})
        if path.endswith("/port-vlans"):
            return grid([{"localVlanId": 1, "nativePorts": ["ETH2"],
                          "tagPorts": [], "untagPorts": []}])
        if path.endswith("/wired-uplink"):
            return httpx.Response(200, json={"errorCode": 0, "result": {
                "wiredUplink": {"uplinkMac": "02-00-00-00-00-02",
                                "name": "sw1", "port": "ETH2",
                                "uplinkPort": "1", "linkStatus": 1,
                                "linkSpeed": 3, "upBytes": 10,
                                "downBytes": 20}}})
        if "/lldp-neighbors" in path:
            return grid([{"portId": 1, "deviceId": "02-00-00-00-00-01",
                          "systemName": "ap1",
                          "neighborPortId": "02-00-00-00-00-01"}])
        if "/device-link-topology" in path:
            return httpx.Response(200, json={"errorCode": 0, "result": [{
                "type": "switch", "successors": []}]})
        return httpx.Response(200, json={"errorCode": 0, "result": {}})
    if name == "librenms":
        if path.endswith("/devices"):
            return httpx.Response(200, json={"devices": [
                {"device_id": 1, "sysName": "sw1", "status": 1}]})
        if path.endswith("/ports"):
            return httpx.Response(200, json={"ports": [
                {"port_id": 7, "ifName": "eth0", "poll_time": 1000}]})
        if "/ports/" in path:
            return httpx.Response(200, json={"port": [{}]})
        listing = {"links": "links", "vlans": "vlans", "fdb": "ports_fdb",
                   "addresses": "ip_addresses"}
        return httpx.Response(200, json={listing[path.rsplit("/", 1)[1]]: []})
    if name == "phpipam":
        data = ([{"id": "3", "subnet": "192.0.2.0", "mask": "24"}]
                if path.endswith("/app/subnets/") else [])
        return httpx.Response(200, json={"success": True, "data": data})
    if name == "oxidized":
        if path.endswith("nodes.json"):
            return httpx.Response(200, json=[
                {"name": "sw1.example.net", "full_name": "sw1.example.net",
                 "model": "ironware", "last": {"status": "success"}}])
        return httpx.Response(200, text="hostname sw1\n")
    return httpx.Response(200, json={"data": []})       # pfsense


# the deepest fetch each fake must drive (paged, per-port, per-node), so a
# fake that stops short can't pass for one that covers the collector
DEEPEST = {
    "opnsense": "GET /api/dhcpv4/leases/searchLease?current=2&rowCount=500",
    "pfsense": "GET /api/v2/diagnostics/arp_table?",
    "unifi": "GET /api/s/default/stat/sta?",
    "omada": "GET /openapi/v3/oma1/sites/Default/lan-networks?page=1&pageSize=100",
    "librenms": "GET /api/v0/ports/7?with=statistics",
    "phpipam": "GET /api/app/subnets/3/addresses/?",
    "oxidized": "GET /node/fetch/sw1.example.net?",
}


def _poll(name, conn, clean_env, monkeypatch, status=200) -> list[httpx.Request]:
    """Every request one collection sends. With a status other than 200,
    every request gets that answer; the collector may raise on it."""
    from patchbay.collectors import all_collectors

    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if status != 200:
            return httpx.Response(status, json={})
        return _answer(name, request)

    real = httpx.Client

    class Recording(real):
        def __init__(self, *a, **k):
            k["transport"] = httpx.MockTransport(handler)
            super().__init__(*a, **k)

    monkeypatch.setattr(httpx, "Client", Recording)
    for k, v in ENV[name].items():
        clean_env.setenv(k, v)
    # a stated cable to a switch: the LibreNMS discard poll reads its port
    pdb.upsert_device(conn, name="sw2", source="lldp", role="switch")
    conn.execute("INSERT INTO links (a_device, a_interface, b_device, "
                 "b_interface, source, last_seen) "
                 "VALUES ('sw1', 'eth0', 'sw2', 'eth1', 'lldp', 0)")
    try:
        all_collectors()[name].collect(load_settings(), conn)
    except Exception:
        if status == 200:
            raise
    return seen


def _assert_reads(name, seen) -> None:
    host = urlsplit(next(v for k, v in ENV[name].items()
                         if k.endswith(("_HOST", "_URL")))).netloc
    for r in seen:
        method, path = r.method, r.url.path
        assert r.url.netloc.decode() == host, f"{name} sent to {r.url}"
        assert method == "GET" or (name, method, path) in NOT_GET, (
            f"{name} sent {method} {path}: patchbay is read-only")
        assert re.fullmatch(PATHS[name], path), (
            f"{name} requested {path}, which isn't on its list in "
            f"tests/test_read_only.py: confirm it is a read, then add it")


@pytest.mark.parametrize("name", sorted(PATHS))
def test_collectors_send_only_reads(conn, clean_env, monkeypatch, name):
    seen = _poll(name, conn, clean_env, monkeypatch)
    sent = [f"{r.method} {r.url.path}?{r.url.query.decode()}" for r in seen]
    assert DEEPEST[name] in sent, sent
    _assert_reads(name, seen)


def test_unifi_sends_a_console_only_reads(conn, clean_env, monkeypatch):
    """UniFi OS (#686): one sign-in, then reads below /proxy/network. What a
    refusal adds is in test_unifi_os.py."""
    def console(name, request):
        path = request.url.path
        if path == "/":
            return httpx.Response(200, text="<title>UniFi OS</title>")
        if request.method == "POST" or path.startswith("/proxy/network/"):
            return httpx.Response(200, json={"meta": {"rc": "ok"}, "data": []})
        return httpx.Response(401, json={})

    monkeypatch.setitem(globals(), "_answer", console)
    seen = _poll("unifi", conn, clean_env, monkeypatch)
    assert seen[-1].url.path == "/proxy/network/api/s/default/stat/sta"
    assert [r.url.path for r in seen if r.method != "GET"] == ["/api/auth/login"]
    _assert_reads("unifi", seen)


@pytest.mark.parametrize("status", [403, 404])
@pytest.mark.parametrize("name", sorted(PATHS))
def test_collectors_send_only_reads_when_refused(conn, clean_env, monkeypatch,
                                                 name, status):
    seen = _poll(name, conn, clean_env, monkeypatch, status)
    assert seen
    _assert_reads(name, seen)


@pytest.mark.parametrize("status", [200, 403, 404])
@pytest.mark.parametrize("name", sorted(PATHS))
def test_test_connection_sends_only_reads(clean_env, monkeypatch, name, status):
    """**Test connection** on Settings: the same reads as the collector."""
    from patchbay import source_check

    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _answer(name, request) if status == 200 else httpx.Response(status, json={})

    real = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: real(
        *a, **{**k, "transport": httpx.MockTransport(handler)}))
    for k, v in ENV[name].items():
        clean_env.setenv(k, v)
    ok, _ = source_check.check(name, load_settings())
    assert seen and ok == (status == 200)
    _assert_reads(name, seen)


# --- what the source could send ---------------------------------------------

WRITE_VERBS = {"post", "put", "patch", "delete", "request", "stream", "send"}

# every call of a write verb in src/patchbay, and why it is allowed. None
# reaches a network device but UniFi's login, which changes nothing there.
ALLOWED_WRITE_CALLS = Counter({
    ("collectors/unifi.py", "client.post"): 1,   # UniFi session login
    ("collectors/omada.py", "client.post"): 1,   # Omada Open API token exchange (read-only grant)
    ("auth.py", "client.post"): 1,               # OIDC code exchange, at the identity provider
    ("transports.py", "client.send"): 1,         # alert webhooks, to the operator's endpoints
    ("alerting.py", "(dispatcher or NullDispatcher()).send"): 1,  # in-process
    ("web.py", "silences.delete"): 1,            # patchbay's own database
    ("web.py", "request.stream"): 1,             # reads the incoming request body, sends nothing
    ("limits.py", "super().send"): 1,            # pyVmomi's socket, to time its answers
    # LibreNMS's overwrite_ip, from the poll's pin step while its mode isn't
    # off, a Sync on Ops, and pin-ips --apply (#304, #307, #309; the tests
    # below)
    ("pin_ips.py", "client.patch"): 1,
    # the update check (#331): one GET of GitHub's latest-release address,
    # which sends nothing about the install, once a day from the poller (the
    # tests at the end)
    ("update_check.py", "client.stream"): 1,
    # the managed monitoring engine's device list (#354, ADR-0007): an add,
    # with the device's address as its IP override and its SNMP credential,
    # and a removal after a confirmation, both from a signed-in session on
    # Settings, and the poll's restore step's add (the tests at the end)
    ("devices.py", "client.post"): 1,
    ("devices.py", "client.delete"): 1,
    # the engine's own disable flag of a device, which pauses its polling
    # and keeps the device and its history (#552): the one field, from the
    # signed-in Polling switch on Settings, and the restore step's pause of a
    # device that it added again (the tests at the end). And its rename of a
    # device, which keeps the device's id, graphs, and event log (#747)
    # Before that, the device's address on Settings as its IP override, for one
    # that has none, so that the engine doesn't look for it at the new name's
    ("devices.py", "client.patch"): 3,
    # read a request's own body, which sends nothing: the setup page's upload of
    # a backup (#360), and the bounded read of its code form and of the sign-in
    # and setup forms (#684, #701)
    ("auth.py", "request.stream"): 2,
})


def test_no_code_path_sends_a_write():
    """Route decorators (`app.post`, `router.post`) declare patchbay's own
    endpoints and are skipped; every other call of a write verb must be on
    the list, so a request to a device that the fakes above never reach
    still fails here."""
    found: Counter = Counter()
    for rel, tree in _sources():
        routes = {id(d) for n in ast.walk(tree)
                  if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                  for d in n.decorator_list}
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr in WRITE_VERBS):
                continue
            owner = node.func.value
            if (id(node) in routes and isinstance(owner, ast.Name)
                    and owner.id in ("app", "router")):
                continue
            found[(rel, ast.unparse(node.func))] += 1
    assert found == ALLOWED_WRITE_CALLS, (
        "a write verb was added or removed. A request that changes a network "
        "device breaks the read-only rule; one that goes elsewhere (an alert "
        "endpoint, the identity provider) belongs in ALLOWED_WRITE_CALLS "
        "with its reason")


# modules that open a connection or run a program without going through
# httpx, and each place that imports one
RAW_MODULES = {"asyncio", "socket", "subprocess", "urllib.request", "http.client",
               "requests", "aiohttp", "paramiko", "pysnmp", "asyncssh",
               "netmiko", "telnetlib", "ftplib", "smtplib", "pexpect"}
ALLOWED_RAW_IMPORTS = {
    ("auth.py", "asyncio"),               # sleeps only
    ("web.py", "asyncio"),                # sleeps and event loop helpers only
    ("mcp_server.py", "asyncio"),         # which event loop a request is on, nothing else (#450)
    ("debug_proxy.py", "asyncio"),        # a forwarder to two fixed engines (#339): no patchbay data
    ("cli.py", "socket"),                 # poller --wait: a TCP connect, no data sent
    ("cli.py", "subprocess"),             # poller: runs `patchbay poll`
    ("healthcheck.py", "urllib.request"), # one GET of this container's own /healthz (#329)
    ("source_check.py", "subprocess"),    # runs itself, to end a connection test in time
    ("plugin_install.py", "subprocess"),  # runs uv to install a container plugin
    ("web.py", "subprocess"),             # git rev-parse for the build label
    ("collectors/vsphere.py", "socket"),  # the default timeout for pyVmomi
    ("limits.py", "socket"),              # ends a request that takes too long
    ("dns_fallback.py", "socket"),        # name lookups: the sources' remembered
                                          # addresses (#307), DNS's answer to compare
                                          # with IPAM, and reverse DNS (#673)
}


def _sources():
    for f in sorted(SRC.rglob("*.py")):
        yield f.relative_to(SRC).as_posix(), ast.parse(f.read_text(encoding="utf-8"))


def test_no_new_raw_network_or_process_access():
    """A request sent another way than httpx, or a program run, escapes the
    scans above: each module that can do that is on a list by importer."""
    found = set()
    for rel, tree in _sources():
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module] + [f"{node.module}.{a.name}" for a in node.names]
            else:
                continue
            for n in names:
                if n in RAW_MODULES or n.split(".")[0] in RAW_MODULES:
                    found.add((rel, n if n in RAW_MODULES else n.split(".")[0]))
    assert found == ALLOWED_RAW_IMPORTS


def test_no_computed_attribute_names():
    """`getattr(client, "po" + "st")` would hide a write from the scan."""
    computed = [f"{rel}:{n.lineno}" for rel, tree in _sources() for n in ast.walk(tree)
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                and n.func.id in ("getattr", "__import__")
                and not (len(n.args) >= 2 and isinstance(n.args[1], ast.Constant)
                         or n.func.id == "__import__" and n.args
                         and isinstance(n.args[0], ast.Constant))]
    assert computed == []


# pyVmomi methods are CamelCase: every one the vSphere collector calls reads
VSPHERE_READS = {"RetrieveContent", "CreateContainerView", "QueryNetworkHint"}
# ...or is about its own session
VSPHERE_SESSION = {"ServiceInstance", "Login", "Logout", "DropConnections"}


def test_vsphere_calls_only_read_methods():
    """`CreateContainerView` makes a view object in this session only; it
    changes nothing in the inventory and ends with the session."""
    tree = ast.parse((SRC / "collectors" / "vsphere.py").read_text(encoding="utf-8"))
    called = {n.func.attr for n in ast.walk(tree)
              if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
              and n.func.attr[:1].isupper()}
    assert called == VSPHERE_READS | VSPHERE_SESSION | {"Clock"}


def test_every_request_to_a_source_has_limits():
    """One that makes its own httpx.Client has no limit on time or size (#237)."""
    found = {rel for rel, tree in _sources() for n in ast.walk(tree)
             if isinstance(n, ast.Call) and ast.unparse(n.func) in (
                 "httpx.Client", "httpx.get", "httpx.post", "httpx.request", "httpx.stream")}
    assert found == {"limits.py",
                     "source_check.py",     # its own limits, in its own process
                     "transports.py",       # alert webhooks, with their own limits
                     "auth.py",             # the identity provider
                     "update_check.py"}     # GitHub's latest release: 10 s, 256 KiB


def test_the_vsphere_connection_test_only_signs_in_and_out():
    tree = ast.parse((SRC / "source_check.py").read_text(encoding="utf-8"))
    func = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_vsphere")
    assert {ast.unparse(n.func) for n in ast.walk(func) if isinstance(n, ast.Call)} == {
        "SmartStubAdapter", "limits.bound_tls", "vsphere.tls_context", "s.verify_for",
        "vim.ServiceInstance('ServiceInstance', stub).RetrieveContent", "vim.ServiceInstance",
        "sessions.Login", "sessions.Logout"}


# --- the pin: the one LibreNMS setting patchbay sets (#304, #307) ------------------

def _imports_of(tree: ast.AST, module: str) -> list[int]:
    lines = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            hit = any(a.name.split(".")[-1] == module for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            hit = (node.module or "").split(".")[-1] == module or any(
                a.name == module for a in node.names)
        else:
            continue
        if hit:
            lines.append(node.lineno)
    return lines


def _function(tree: ast.Module, name: str) -> ast.FunctionDef:
    return next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name)


# where pin_ips may be imported: each function, by file
PIN_IMPORTERS = {"cli.py": {"cmd_pin_ips"}, "poll.py": {"_pin"},
                 # Ops: the plan you confirm, and the Sync that writes it (#309)
                 "web.py": {"ops_pins_plan", "ops_pins_sync"}}
# the calls that write to LibreNMS, outside pin_ips itself: each function
# that may make one, by file
PIN_WRITES = {"pin_ips.poll_step", "pin_ips.sync", "pin_ips.apply"}
PIN_WRITERS = {("cli.py", "cmd_pin_ips"), ("poll.py", "_pin"), ("web.py", "ops_pins_sync")}


def _functions(tree: ast.Module) -> list[ast.FunctionDef]:
    return [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]


def test_only_the_pin_step_the_ops_sync_and_the_cli_command_reach_pin_ips():
    """The collectors, the pages that only read, and the MCP server never
    import it. Each file on the list imports it only inside the functions on
    it."""
    found = {rel for rel, tree in _sources() if _imports_of(tree, "pin_ips")}
    assert found == set(PIN_IMPORTERS)
    # nor by name, as importlib.import_module("patchbay.pin_ips") would
    named = {rel for rel, tree in _sources() for n in ast.walk(tree)
             if isinstance(n, ast.Constant) and isinstance(n.value, str)
             and re.search(r"(^|[./])pin_ips($|[./])", n.value)}
    assert named <= {"pin_ips.py"}
    for rel, funcs in PIN_IMPORTERS.items():
        tree = ast.parse((SRC / rel).read_text(encoding="utf-8"))
        inside = sorted(line for f in _functions(tree) if f.name in funcs
                        for line in _imports_of(f, "pin_ips"))
        assert _imports_of(tree, "pin_ips") == inside, rel
        assert {f.name for f in _functions(tree) if _imports_of(f, "pin_ips")} == funcs


def test_only_listed_functions_write_through_pin_ips():
    """A write reaches LibreNMS through `poll_step`, `sync`, or `apply`:
    only the pin step, the Ops Sync, and the CLI command call one."""
    calls = set()
    for rel, tree in _sources():
        if rel == "pin_ips.py":
            continue
        for f in _functions(tree):
            if any(isinstance(n, ast.Call) and ast.unparse(n.func) in PIN_WRITES
                   for n in ast.walk(f)):
                calls.add((rel, f.name))
    assert calls == PIN_WRITERS


def test_the_ops_pin_requests_are_gated_by_the_mode():
    """Each Ops pin request that reads or writes LibreNMS refuses first while
    the mode is off (`_pins_open`); tests/test_pin_ips.py checks it answers
    409 and sends nothing."""
    tree = ast.parse((SRC / "web.py").read_text(encoding="utf-8"))
    for f in _functions(tree):
        if f.name in PIN_IMPORTERS["web.py"]:
            called = [ast.unparse(n.func) for n in ast.walk(f) if isinstance(n, ast.Call)]
            assert "_pins_open" in called, f.name
    gate = next(f for f in _functions(tree) if f.name == "_pins_open")
    assert "pins.WRITING" in ast.unparse(gate)


def test_the_poll_pins_only_while_the_mode_is_not_off():
    """`_pin` is called once, from the cycle, under a test of the setting."""
    tree = ast.parse((SRC / "poll.py").read_text(encoding="utf-8"))
    calls = [(n, parents) for n, parents in _with_parents(tree)
             if isinstance(n, ast.Call) and ast.unparse(n.func) == "_pin"]
    assert len(calls) == 1
    _, parents = calls[0]
    assert any(isinstance(p, ast.If) and "settings.librenms_pin_ips in ('once', 'follow')"
               in ast.unparse(p.test) for p in parents)
    assert any(isinstance(p, ast.FunctionDef) and p.name == "_run" for p in parents)


def _with_parents(tree: ast.AST, parents: tuple = ()):
    yield tree, parents
    for child in ast.iter_child_nodes(tree):
        yield from _with_parents(child, (*parents, tree))


def test_no_write_token_is_left():
    """#307 dropped PATCHBAY_LIBRENMS_WRITE_TOKEN: the pin writes with the
    token patchbay polls with."""
    named = {rel for rel, tree in _sources() for n in ast.walk(tree)
             if isinstance(n, ast.Constant) and isinstance(n.value, str)
             and "WRITE_TOKEN" in n.value}
    assert named == set()


def test_pin_ips_patches_one_field():
    """Its one PATCH sends `{"field": FIELD, "data": ...}`, and FIELD is
    overwrite_ip: no other field, and no other verb."""
    from patchbay import pin_ips

    assert pin_ips.FIELD == "overwrite_ip"
    tree = ast.parse((SRC / "pin_ips.py").read_text(encoding="utf-8"))
    call = next(n for n in ast.walk(tree) if isinstance(n, ast.Call)
                and ast.unparse(n.func) == "client.patch")
    body = next(k.value for k in call.keywords if k.arg == "json")
    assert ast.unparse(body) == "{'field': FIELD, 'data': row.target}"


# --- the update check: the one request that leaves for no source (#331) -------

def test_the_update_check_is_one_get_and_only_the_poller_runs_it():
    """It reads GitHub's latest-release address, so it is no write to a network
    device. Only `patchbay poll` (the poller's cycle, never the web app) calls
    it on a schedule, `fetch` makes the one request, with a GET, and the web
    app asks only when the Ops **Check now** button posts (`check_now`, #611)."""
    from patchbay import update_check

    assert update_check.URL == ("https://api.github.com/repos/dsmorgan/patchbay"
                                "/releases/latest")
    tree = ast.parse((SRC / "update_check.py").read_text(encoding="utf-8"))
    fetch = _function(tree, "fetch")
    stream = next(n for n in ast.walk(fetch) if isinstance(n, ast.Call)
                  and ast.unparse(n.func) == "client.stream")
    assert [ast.unparse(a) for a in stream.args] == ["'GET'", "URL"]
    assert not stream.keywords
    # who may reach the module, by file: the poller's command runs the check,
    # and the pages and the demo only read what it stored
    used = set()
    for rel, t in _sources():
        if rel == "update_check.py":
            continue
        for n in ast.walk(t):
            if isinstance(n, ast.ImportFrom) and (n.module or "").split(".")[-1] == "update_check":
                used |= {(rel, a.name) for a in n.names}
            elif (isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name)
                    and n.value.id == "update_check"):
                used.add((rel, n.attr))
            elif isinstance(n, ast.Import) and any(
                    a.name.endswith("update_check") for a in n.names):
                used.add((rel, "import"))
    assert used == {("cli.py", "run"), ("web.py", "view"), ("web.py", "check_now"),
                    ("web.py", "Refused"), ("demo.py", "STATE_KEY")}
    # in web.py, one function calls check_now, and it is the POST handler of
    # /ops/update-check: no GET or page render can trigger the request
    web = ast.parse((SRC / "web.py").read_text(encoding="utf-8"))
    asking = [f for f in _functions(web) if any(
        isinstance(n, ast.Call) and ast.unparse(n.func) == "update_check.check_now"
        for n in ast.walk(f))]
    assert [f.name for f in asking] == ["ops_update_check"]
    assert [ast.unparse(d) for d in asking[0].decorator_list] == ["app.post('/ops/update-check')"]
    callers = {(rel, f.name) for rel, t in _sources() if rel == "cli.py"
               for f in _functions(t)
               if any(isinstance(n, ast.Call) and ast.unparse(n.func) == "update_check.run"
                      for n in ast.walk(f))}
    assert callers == {("cli.py", "cmd_poll")}
    # inside the module, only `_ask_and_store` reaches `fetch`, and only `run`
    # and `check_now` call it
    def reaching(name):
        return {f.name for f in _functions(tree) if any(
            isinstance(n, ast.Name) and n.id == name and isinstance(n.ctx, ast.Load)
            for n in ast.walk(f))}
    assert reaching("fetch") == {"_ask_and_store"}
    assert reaching("_ask_and_store") == {"run", "check_now"}


# --- what the monitoring engine's setup writes (#350, ADR-0007) --------------

# Every engine command that the setup script of the monitoring engine's image
# runs, and why it may: each writes to the managed engine (ADR-0007, "Setup by
# the image"), never to a network device. A new command needs an entry here.
ENGINE_SETUP = Path(__file__).resolve().parents[1] / "images" / "monitor" / "setup.sh"
ENGINE_WRITES = {
    "user:add": "the service account `patchbay`, when there is none",
    "config:set": "the discovery interval, service_discovery_frequency, when unset; and "
                  "password.uncompromised = false around the one user:add call, restored after it (#399)",
    "config:clear": "the engine's config cache, after the script removes the breach setting's row "
                    "that it added",
    "api:token-create": "the service account's token, when the link file has none that works, "
                        "or when patchbay asks for a rotation (#353)",
    "api:token-revoke": "tokens the script made that it can't use, and the service account's "
                        "earlier tokens, which nothing reads: after a rotation, only once "
                        "patchbay's poller has polled with the new one (#353)",
}
# the one statement that changes the engine's database (#353): its own
# account's password, on a rotation that patchbay asked for
ENGINE_ROTATE_DB = ENGINE_SETUP.with_name("rotate-db.php")
ENGINE_DB_WRITES = {"SET PASSWORD": "the engine's own database password, on a rotation"}
# the files the setup writes outside the engine: the link file and the
# rotations' state files in the link folder, and the database password in
# engine-secrets (#353)
LINK_PATH = "/run/patchbay/link"
# the requests volume (#353): patchbay writes it; the engine reads it, and
# removes one file there, the request to change an SNMP credential's secret
# (#415), the one request that holds a secret
REQUESTS_PATH = "/run/patchbay/requests"
# the config backup engine's own requests volume (#425): patchbay writes it,
# and only that engine reads it, so it never sees an SNMP secret
CB_REQUESTS_PATH = "/run/patchbay/requests-config-backup"
# the one patchbay module that writes both volumes
REQUESTS_WRITERS = {"rotation.py": "the rotation requests, the poller's acknowledgment, the "
                                   "request to change an SNMP credential's secret (#415), and "
                                   "through put_request, the config backup engine's requests "
                                   "to forget a host key (#425)"}
# who calls rotation.put_request, the config backup engine's way in, and the
# signed-in routes that call that caller
PUT_REQUEST_CALLERS = {("host_keys.py", "forget")}
FORGET_ROUTES = {("web.py", "settings_host_key_forget")}
# what the config backup engine's host key service changes, in its own
# folder (hostkeys/), as the engine's user: never router.db or the config
HOSTKEYS_WRITES = {
    "known_hosts": "a device's recorded key; the lines of a forgotten key are removed",
    "router.db": "its copy of patchbay's list, with the devices that have a key",
    "state.json": "how each device stands, which patchbay reads"}
# ...and the folder itself: made when it's missing, and kept at mode 2750
HOSTKEYS_FOLDER_WRITES = ["Dir.mkdir(@keys_dir, 0o750)", "File.chmod(0o2750, '.')"]


def _mentions(text: str, path: str) -> bool:
    """Whether TEXT names PATH itself, not a longer path that starts with it."""
    return re.search(re.escape(path) + r"(?![-\w])", text) is not None
# the change of an SNMP credential's secret in the engine (#415): its script,
# and the one way that it changes the engine, through LibreNMS's models
ENGINE_ROTATE_SNMP = ENGINE_SETUP.with_name("rotate-snmp.php")
ENGINE_SNMP_WRITES = {"$secret->save()": "the secret row that only the request's devices use",
                      "$own->save()": "a new secret row for devices that shared theirs",
                      "$dpm->save()": "those devices' SNMP method, which points at the new row"}


def test_the_engine_setup_runs_only_listed_engine_commands():
    text = ENGINE_SETUP.read_text(encoding="utf-8")
    code = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
    used = set(re.findall(r"\blnms\s+([a-z]+:[a-z-]+)", code))
    # (the fallback command that it logs uses two of the same)
    assert used == set(ENGINE_WRITES)
    # its SQL reads, but for two statements (#399), each on one row it names
    statements = re.findall(r'sql "([^"]*)"', code)
    writes = [s for s in statements if not s.lstrip().startswith("select ")]
    assert statements and len(writes) == 2
    assert sorted(w.split()[0] for w in writes) == ["delete", "update"]
    for w in writes:
        if w.startswith("delete "):
            # the breach setting's row, which the script added a moment before
            assert w == "delete from config where config_name = 'password.uncompromised'"
        else:
            # the stack's own account: by id, name, kind, and mark
            assert w.startswith("update users set password = null where user_id = ")
            assert all(k in w for k in ("username = '$account'", "auth_type = 'mysql'", "descr = '$mark'"))
    # with the old or new password (#353), or to check the file's (#404), only reads
    # sql_pw <password> <statement>: the statement is the last argument
    with_pw = [re.findall(r'"([^"]*)"', ln)[-1] for ln in code.splitlines()
               if re.search(r"\bsql_pw ", ln) and not ln.lstrip().startswith("sql_pw()")]
    assert with_pw == ["select 1"] * 4


# Each read of a shared volume, by module (#351, ADR-0007): the one module that
# names the link volume's path, and what it reads there.
SHARED_READS = {
    "managed.py": "monitor.json (the monitoring engine's address and token) and "
                  "config-backup.json (the config backup engine's address) in the link volume",
    "rotation.py": "the engine's state of each rotation, and whether its database refuses "
                   "the password file, in the link volume (#353, #404)",
}


def test_the_engines_password_change_is_its_one_database_write():
    code = "\n".join(ln for ln in ENGINE_ROTATE_DB.read_text(encoding="utf-8").splitlines()
                     if not ln.lstrip().startswith("//"))
    statements = re.findall(r"->(?:exec|query|prepare)\('([^']*)'", code)
    assert statements and all(s == "SELECT 1" or s.startswith(tuple(ENGINE_DB_WRITES))
                              for s in statements)
    # the change, and setting the old one back, each as the stored form
    assert code.count("'SET PASSWORD = ' . $db->quote(stored(") == 2
    assert "FOR " not in code                              # never another account's


def test_the_reset_on_ops_sets_only_the_engines_own_password():
    """The reset that Ops shows when the engine's database refuses its
    password (#404). patchbay never runs it; the operator does, on the host.
    Its one change is SET PASSWORD on the engine's own account, in the stored
    form, read from the file inside the container: no password, hash, or
    argument that carries one is in the command."""
    from patchbay import rotation
    script = rotation.RESET_SCRIPT
    sql = re.findall(r"printf '([^']*)'", script)
    statements = [s for s in sql if "PRIVILEGES" in s or "PASSWORD" in s]
    assert statements == ['FLUSH PRIVILEGES;\\nSET PASSWORD FOR librenms@"%%" = "*%s";\\n']
    # the stack's account, as the stack file makes it
    root = ENGINE_SETUP.parents[2]
    template = (root / "stack" / "compose.template.yaml").read_text(encoding="utf-8")
    assert "MARIADB_USER: librenms\n" in template and "DB_USER: librenms\n" in template
    assert " -p" not in script and "--password" not in script and "MYSQL_PWD=$(cat \"$file\")" in script
    assert "--skip-networking" in script and "file=/run/patchbay/engine/db-password\n" in script
    # the database image's digest (#515) is the one long hex in them
    commands = (rotation.RESET + rotation.RESET_UNITS).replace(rotation.UNITS_DB_IMAGE, "")
    assert not re.search(r"[0-9A-Fa-f]{32}", commands)
    # the Podman variant names the bundle's image and volumes
    unit = (root / "quadlet" / "patchbay-monitor-db.container").read_text(encoding="utf-8")
    assert f"Image={rotation.UNITS_DB_IMAGE}\n" in unit
    assert "Volume=patchbay-dbdata.volume:/var/lib/mysql\n" in unit
    assert "Volume=patchbay-engine-secrets.volume:/run/patchbay/engine:ro\n" in unit
    for name in ("dbdata", "engine-secrets"):
        assert f"VolumeName=patchbay-{name}\n" in (
            root / "quadlet" / f"patchbay-{name}.volume").read_text(encoding="utf-8")
    assert "-v patchbay-dbdata:/var/lib/mysql " in rotation.RESET_UNITS
    assert "-v patchbay-engine-secrets:/run/patchbay/engine:ro " in rotation.RESET_UNITS


def test_only_the_engines_write_the_link_volume():
    """patchbay mounts the link volume read-only. Only the monitoring engine's
    setup (monitor.json) and the config backup engine's entrypoint
    (config-backup.json) write it, and the modules of patchbay that name its
    path only read (`rotation.py` writes the requests volume, checked below)."""
    assert f"link_dir={LINK_PATH}\n" in ENGINE_SETUP.read_text(encoding="utf-8")
    backup = ENGINE_SETUP.parents[1] / "config-backup" / "entrypoint.sh"
    # its own volume: the container that connects to devices never mounts the
    # `link` volume, which holds the monitoring token
    assert f"link_dir={LINK_PATH}-config-backup\n" in backup.read_text(encoding="utf-8")
    assert sorted(rel for rel, _ in _sources()
                  if LINK_PATH in (SRC / rel).read_text(encoding="utf-8")) == sorted(SHARED_READS)
    tree = ast.parse((SRC / "managed.py").read_text(encoding="utf-8"))
    calls = {ast.unparse(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call)}
    assert not calls & {"os.rename", "os.replace", "os.remove", "os.unlink", "os.chmod",
                        "os.chown", "os.makedirs", "os.mkdir", "shutil.copy", "open"}
    # the one open() is os.open() with a read-only flag
    assert "os.O_RDONLY" in ast.unparse(tree) and "O_WRONLY" not in ast.unparse(tree)
    root = ENGINE_SETUP.parents[2]
    writers = sorted(str(p.relative_to(root)) for p in (root / "images").rglob("*")
                     if p.is_file() and LINK_PATH in p.read_text(encoding="utf-8", errors="ignore"))
    # the two engines' writers: the monitoring engine's setup and the config
    # backup engine's entrypoint (#408)
    # (and each image's Dockerfile, which makes the mount point, #438)
    assert writers == ["images/config-backup/Dockerfile", "images/config-backup/entrypoint.sh",
                       "images/monitor/Dockerfile", "images/monitor/setup.sh"]


def test_only_the_rotation_module_writes_the_requests_volume():
    """patchbay writes the requests volume from one module (#353). The
    engine's setup reads it, and removes only the SNMP request (#415), which
    holds a secret, once its state file says how the change ended."""
    for path in (REQUESTS_PATH, CB_REQUESTS_PATH):
        assert [rel for rel, _ in _sources()
                if _mentions((SRC / rel).read_text(encoding="utf-8"), path)] == sorted(REQUESTS_WRITERS)
    root = ENGINE_SETUP.parents[2]

    def readers(path):
        return sorted(str(p.relative_to(root)) for p in (root / "images").rglob("*") if p.is_file()
                      and _mentions(p.read_text(encoding="utf-8", errors="ignore"), path))
    # the requests volume: the monitoring engine's setup alone, and the mount
    # point that its image makes for the volume (#671)
    assert readers(REQUESTS_PATH) == ["images/monitor/Dockerfile", "images/monitor/setup.sh"]
    # the config backup engine's: its host key service, and the mount point
    # that its image makes for the volume (#438)
    assert readers(CB_REQUESTS_PATH) == ["images/config-backup/Dockerfile",
                                         "images/config-backup/hostkeys.rb"]
    template = (root / "stack" / "compose.template.yaml").read_text(encoding="utf-8")
    assert f"- requests:{REQUESTS_PATH}  " in template                  # patchbay and its poller
    assert f"      - requests:{REQUESTS_PATH}                  # removes an SNMP request" in template
    assert f"- requests:{REQUESTS_PATH}:ro" not in template
    assert template.count(f"- requests-config-backup:{CB_REQUESTS_PATH}  ") == 1     # patchbay, poller
    assert template.count(f"- requests-config-backup:{CB_REQUESTS_PATH}:ro") == 1    # config-backup
    # the host key service only reads there: it opens, lists, and parses
    hostkeys = (root / "images" / "config-backup" / "hostkeys.rb").read_text(encoding="utf-8")
    uses = [ln for ln in hostkeys.splitlines() if "@requests" in ln]
    assert uses and not [ln for ln in uses if re.search(
        r"File\.(write|open|unlink|delete|rename|chmod|chown)|FileUtils|Dir\.mkdir", ln)]
    callers = {(rel, f.name) for rel, tree in _sources() for f in _functions(tree)
               for c in ast.walk(f) if isinstance(c, ast.Call)
               and ast.unparse(c.func) == "rotation.put_request"}
    assert callers == PUT_REQUEST_CALLERS
    # host_keys.forget: called only from its route, which takes a signed-in
    # session on this site (_login_editor)
    trees = dict(_sources())
    forgets = {(rel, f.name) for rel, tree in trees.items() for f in _functions(tree)
               for c in ast.walk(f) if isinstance(c, ast.Call)
               and ast.unparse(c.func) == "host_keys.forget"}
    assert forgets == FORGET_ROUTES
    for _, route in FORGET_ROUTES:
        assert "Depends(_login_editor)" in ast.unparse(_function(trees["web.py"], route))
    # the host key service writes only its own files in hostkeys/ (through
    # write), and removes only known_hosts lines that a request names, its
    # leftover temporary files, and its copy of a list that isn't patchbay's
    written = set(re.findall(r"write\(@(known|keyed|state),", hostkeys))
    assert written == {"known", "keyed", "state"}
    names = dict(re.findall(r"@(known|keyed|state) = '([a-z_.]+)'", hostkeys))
    assert sorted(names.values()) == sorted(HOSTKEYS_WRITES)
    assert "lines -= gone" in hostkeys and "req['keys'].include?(fingerprint(l))" in hostkeys
    unlinks = sorted(set(re.findall(r"File\.unlink\(([^)]+)\)", hostkeys)))
    assert unlinks == ["@keyed", "n", "tmp"]
    assert "File.rename(tmp, path)" in hostkeys and hostkeys.count("File.rename(") == 1
    code = "\n".join(ln for ln in hostkeys.splitlines() if not ln.lstrip().startswith("#"))
    assert re.findall(r"(?:Dir\.mkdir|File\.chmod|FileUtils\.\w+|File\.chown|File\.symlink|"
                      r"File\.link|File\.truncate|Dir\.rmdir)\([^)]*\)", code) == HOSTKEYS_FOLDER_WRITES
    # the one process it starts, besides a test's stand-in for the key
    # exchange: Oxidized's loader, for the engine folder's own models
    # (models.rb --local), which writes nothing of its own
    assert re.findall(r"\b(?:Process\.spawn|IO\.popen|system|exec|spawn|Open3\.\w+)\(|`", code) == [
        "Process.spawn(", "IO.popen("]
    assert "IO.popen([@keyscan, '--', *batch]" in code        # the tests' stand-in (--keyscan)
    assert "Process.spawn(RbConfig.ruby, @checker, '--local'" in code
    models = "\n".join(ln for ln in (root / "images" / "config-backup" / "models.rb").read_text(
        encoding="utf-8").splitlines() if not ln.lstrip().startswith("#"))
    assert "--local" in models and not re.search(r"File\.(write|open|unlink|delete|rename|chmod|chown)|FileUtils|Dir\.mkdir|"
                         r"\bsystem\(|`|IO\.popen|Process\.spawn", models.split("map = Dir.mktmpdir")[0])
    # the engine's one removal there: the SNMP request, by its variable
    code = "\n".join(ln for ln in ENGINE_SETUP.read_text(encoding="utf-8").splitlines()
                     if not ln.lstrip().startswith("#"))
    removals = [ln.strip() for ln in code.splitlines() if re.search(r"\brm\b", ln)
                and "requests" in ln or re.search(r'rm -f "\$req"', ln)]
    assert removals == ['rm -f "$req" 2> /dev/null || log "couldn\'t remove the SNMP request: '
                        'patchbay removes it when it records how the change ended"']
    # its one change to the folder: the folder's own owner and mode (#671)
    changes = [ln.strip() for ln in code.splitlines()
               if re.search(r"\b(chown|chmod|mv|mkdir|touch|ln|cp)\b.*requests_dir", ln)]
    assert changes == ['elif chmod 00700 "$requests_dir" && chown -h "$requester:$requester" "$requests_dir"; then']
    assert 'req=$requests_dir/$kind.json' in code and "kind=monitor-snmp" in code
    # patchbay's own removal: that request, with the nonce it waits for
    tree = ast.parse((SRC / "rotation.py").read_text(encoding="utf-8"))
    unlinks = [f.name for f in _functions(tree) if any(
        isinstance(n, ast.Call) and ast.unparse(n.func) in ("os.unlink", "os.remove")
        for n in ast.walk(f))]
    # (and _write's own temporary file, when its write fails)
    assert unlinks == ["_write", "discard_snmp"]


def test_the_snmp_request_is_the_one_file_with_a_secret():
    """The request to change an SNMP credential's secret (#415) is written
    whole, mode 600, and renamed into place; no other request carries more
    than a nonce."""
    tree = ast.parse((SRC / "rotation.py").read_text(encoding="utf-8"))
    write = ast.unparse(_function(tree, "_write"))
    assert ", 384)" in write and "os.O_EXCL" in write       # 0o600 and "os.replace(tmp, path)" in write
    snmp = ast.unparse(_function(tree, "write_snmp"))
    assert "_write(f'{SNMP}.json', doc)" in snmp
    # snmp_rotation.py hands the request to rotation.py and never names the folder
    text = (SRC / "snmp_rotation.py").read_text(encoding="utf-8")
    assert "rotation.write_snmp(" in text and "open(" not in text


def test_the_engines_snmp_change_writes_only_through_its_models():
    """rotate-snmp.php changes the engine only by saving LibreNMS's models:
    a secret row, a new one, and a device's SNMP method. No SQL of its own,
    no removal, no program, and it checks every device before the one
    transaction that saves."""
    code = "\n".join(ln for ln in ENGINE_ROTATE_SNMP.read_text(encoding="utf-8").splitlines()
                     if not ln.lstrip().startswith("//"))
    assert sorted(set(re.findall(r"\$\w+->save\(\)", code))) == sorted(ENGINE_SNMP_WRITES)
    for banned in ("DB::statement", "DB::insert", "DB::update", "DB::delete", "DB::unprepared",
                   "->delete(", "->forceDelete(", "->update(", "->insert(", "exec(", "shell_exec",
                   "system(", "passthru", "proc_open", "popen", "`", "->exec(", "->query("):
        assert banned not in code, banned
    assert code.count("DB::transaction(") == 1
    # the check over SNMP comes before the transaction
    assert code.index("->probe(") < code.index("DB::transaction(")
    # it prints only its two lines, through one function
    assert re.findall(r"\b(?:echo|print|printf|var_dump|print_r)\b", code) == ["echo"]
    # it never opens a file: the request comes on stdin
    assert "fopen(" not in code and "file_get_contents(" not in code
    assert "stream_get_contents(STDIN" in code
    # setup.sh runs it as the engine's own user, with the request that jread
    # read from its one descriptor on stdin, never the path, which patchbay's
    # user could swap for a link after the checks
    setup = ENGINE_SETUP.read_text(encoding="utf-8")
    assert ('sed -n 2p | gosu librenms:librenms php "$snmp_php" "$nonce"') in setup
    assert '< "$req"' not in setup
    assert setup.count('jread snmp "$req" "$kind" "$requester"') == 1
    assert "snmp_php=/usr/local/lib/patchbay/rotate-snmp.php\n" in setup


# The config backup engine's folder (#356, ADR-0007): patchbay writes its
# device list and its config there, from one module, and only when the
# engine is managed. The engine's watcher only reads them and signals Oxidized.
CONFIGS_PATH = "/run/patchbay/configs"
CONFIGS_WRITERS = {"config_backup.py": "the managed config backup engine's config and router.db"}


def test_only_the_config_backup_module_writes_the_engines_folder():
    assert [rel for rel, _ in _sources()
            if CONFIGS_PATH in (SRC / rel).read_text(encoding="utf-8")] == sorted(CONFIGS_WRITERS)
    tree = ast.parse((SRC / "config_backup.py").read_text(encoding="utf-8"))
    calls = {ast.unparse(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call)}
    # it writes by temporary file and rename, and sends nothing
    assert {"os.rename", "os.fchown", "os.fchmod"} <= calls
    assert not any(c.startswith(("httpx", "subprocess", "socket", "urllib")) for c in calls)
    # only the poll's step, the login routes, the setup page's restore
    # (#360, once the backup is in place), and the switch of a hand-written
    # engine to patchbay's files (#470), once confirmed, call its write
    callers = set()
    for rel, tree in _sources():
        for fn in (n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef,
                                                                 ast.AsyncFunctionDef))):
            if any(isinstance(c, ast.Call) and ast.unparse(c.func) == "config_backup.write"
                   for c in ast.walk(fn)):
                callers.add((rel, fn.name))
    assert callers == {("poll.py", "_config_backup"), ("web.py", "_login_change"),
                       ("setup_restore.py", "_after"),
                       ("web.py", "settings_logins_switch"), ("web.py", "_write_backup_files")}
    # ...the last for Settings > Devices (#552): its signed-in add with a
    # login, its edit, and its login and backup switches
    web = dict(_sources())["web.py"]
    assert {fn.name for fn in _functions(web) if any(
        isinstance(c, ast.Call) and ast.unparse(c.func) == "_write_backup_files"
        for c in ast.walk(fn))} == {"devices_add", "_device_login_change", "devices_edit"}
    for route in ("devices_backup", "devices_login"):
        assert "Depends(_login_editor)" in ast.unparse(_function(web, route))
    # and only a confirmed switch, from a signed-in session on this site,
    # asks it to keep copies of the hand-written files and replace them
    keeping = {(rel, fn.name) for rel, tree in _sources() for fn in _functions(tree)
               for c in ast.walk(fn) if isinstance(c, ast.Call)
               and ast.unparse(c.func) == "config_backup.ask_keep"}
    assert keeping == {("web.py", "settings_logins_switch")}
    assert "Depends(_login_editor)" in ast.unparse(
        _function(dict(_sources())["web.py"], "settings_logins_switch"))
    template = (SRC.parents[1] / "stack" / "compose.template.yaml").read_text(encoding="utf-8")
    assert "/run/patchbay/configs # the config backup engine's files" in template


# --- the managed engine's device list (#354, ADR-0007) ------------------------

# where devices.py may be imported, and the functions that call its writes
DEVICE_IMPORTERS = {"web.py": None, "poll.py": {"_restore"}}
DEVICE_WRITERS = {("web.py", "devices_add", "add"), ("web.py", "devices_remove", "remove"),
                  ("web.py", "devices_polling", "set_polling"), ("web.py", "devices_edit", "rename"),
                  ("devices.py", "restore_step", "add"), ("devices.py", "restore_step", "set_polling")}


def test_only_settings_and_the_restore_step_write_devices():
    """devices.py sends four writes to the managed monitoring engine. Only
    the four Settings routes and the poll's restore step reach them: never
    a collector, another page, the command line, or the MCP server."""
    trees = dict(_sources())
    assert {rel for rel, tree in trees.items() if _imports_of(tree, "devices")} \
        == set(DEVICE_IMPORTERS)
    assert {f.name for f in _functions(trees["poll.py"]) if _imports_of(f, "devices")} \
        == DEVICE_IMPORTERS["poll.py"]
    calls = set()
    for rel, tree in trees.items():
        for f in _functions(tree):
            for n in ast.walk(f):
                if not isinstance(n, ast.Call):
                    continue
                name = ast.unparse(n.func)
                if name in ("managed_devices.add", "managed_devices.remove",
                            "managed_devices.set_polling", "managed_devices.rename") or (
                        rel == "devices.py" and name in ("add", "remove", "set_polling", "rename")):
                    calls.add((rel, f.name, name.rpartition(".")[2]))
    assert calls == DEVICE_WRITERS


def test_the_device_writes_go_only_to_the_managed_engine():
    """Each write starts from `_base`, which refuses an engine that the stack
    doesn't run, and the routes check the same before they read the list."""
    from patchbay import devices
    trees = dict(_sources())
    assert "_base(settings)" in ast.unparse(_function(trees["devices.py"], "rename"))
    for name in ("add", "remove", "set_polling"):
        assert "base = _base(settings)" in ast.unparse(_function(trees["devices.py"], name))
    for route in ("devices_add", "devices_remove", "devices_polling", "devices_edit", "devices_credential_add",
                  "devices_credential_remove", "devices_credential_rotate", "devices_edit"):
        assert "_device_settings()" in ast.unparse(_function(trees["web.py"], route))
        assert "Depends(_device_editor)" in ast.unparse(_function(trees["web.py"], route))
    # the change of an SNMP credential's secret (#415), and of the credential
    # of a device (#748): only those signed-in routes ask the engine for it
    asks = {(rel, f.name) for rel, tree in trees.items() for f in _functions(tree)
            for n in ast.walk(f) if isinstance(n, ast.Call)
            and ast.unparse(n.func) in ("snmp_rotation.ask", "snmp_rotation.ask_device", "rotation.write_snmp")}
    assert asks == {("web.py", "devices_credential_rotate"), ("web.py", "devices_edit"),
                    ("snmp_rotation.py", "_send")}

    class Unmanaged:
        librenms_url, librenms_token, managed = "http://librenms.example.net", "t", ()
    with pytest.raises(devices.Unavailable):
        devices.add(Unmanaged(), {"name": "sw1", "address": "192.0.2.1"},
                    {"name": "c", "version": "v2c"}, {"community": "x"})
    with pytest.raises(devices.Unavailable):
        devices.remove(Unmanaged(), "sw1")
    with pytest.raises(devices.Unavailable):
        devices.set_polling(Unmanaged(), "sw1", True)
    with pytest.raises(devices.Unavailable):
        devices.rename(None, Unmanaged(), {}, "test", "sw1", "sw2")


def test_the_pause_patches_only_the_disable_flag():
    """The PATCH of a device that devices.py sends (#552) sets the engine's own
    disable flag, by the device's id, with 1 or 0: no other field. The others
    are LibreNMS's rename, which has no body, and before it, the device's
    address on Settings as its IP override (#747). That
    field is LibreNMS's `disabled`, which its device model lets the API set
    (`$fillable` in app/Models/Device.php of the release the engine image
    pins), and which keeps the device and its history."""
    from patchbay import devices

    assert devices.PAUSE_FIELD == "disabled"
    tree = ast.parse((SRC / "devices.py").read_text(encoding="utf-8"))
    call = next(n for n in ast.walk(_function(tree, "set_polling")) if isinstance(n, ast.Call)
                and ast.unparse(n.func) == "client.patch")
    assert ast.unparse(call.args[0]) == "f'{base}{API}/{found}'"
    rename = next(n for n in ast.walk(_function(tree, "_rename_there")) if isinstance(n, ast.Call)
                  and ast.unparse(n.func) == "client.patch")
    url = rename.args[0]
    assert isinstance(url, ast.JoinedStr) and [
        ast.unparse(v.value) if isinstance(v, ast.FormattedValue) else v.value
        for v in url.values] == ["base", "API", "/", "found", "/rename/", "quote(new, safe='')"]
    assert [k.arg for k in rename.keywords] == ["headers"]
    body = next(k.value for k in call.keywords if k.arg == "json")
    assert ast.unparse(body) == "{'field': PAUSE_FIELD, 'data': 1 if paused else 0}"
    assert devices.ADDRESS_FIELD == "overwrite_ip"
    hold = _function(tree, "_hold_address")
    call = next(n for n in ast.walk(hold) if isinstance(n, ast.Call)
                and ast.unparse(n.func) == "client.patch")
    assert ast.unparse(call.args[0]) == """f"{base}{API}/{row['device_id']}\""""
    body = next(k.value for k in call.keywords if k.arg == "json")
    assert ast.unparse(body) == "{'field': ADDRESS_FIELD, 'data': address}"
    assert "address = (device['name'], device['address'])" in ast.unparse(hold)


# --- the managed config backup engine's repository (#357, ADR-0007) ----------

# patchbay reads the engine's git repository, its device list, and its
# hook's status files with dulwich, a git library, from one module. No
# process is spawned for it: no `git` binary runs, so nothing can refresh an
# index or take a lock (what GIT_OPTIONAL_LOCKS=0 would guard against), and
# RAW_MODULES above stays without a new entry. These are dulwich's modules
# that config_repo may import: the object store, objects, refs, the walker,
# and tree diffs, which read files and never write or run a program. Never
# dulwich.porcelain, dulwich.client, dulwich.repo (hooks), or anything that
# fetches, packs, or commits.
REPO_READER = "config_repo.py"
DULWICH_READS = {"dulwich.object_store", "dulwich.objects", "dulwich.diff_tree",
                 "dulwich.refs"}
# the calls that would write a file, link, or folder, or change its mode
FILE_WRITES = {"open", "os.write", "os.rename", "os.replace", "os.unlink", "os.remove",
               "os.mkdir", "os.makedirs", "os.rmdir", "os.chmod", "os.fchmod", "os.chown",
               "os.fchown", "os.symlink", "os.link", "os.truncate", "os.ftruncate",
               "os.utime", "shutil.rmtree", "shutil.move", "shutil.copy", "tempfile.mkstemp"}


def test_only_the_repository_reader_imports_dulwich_and_only_to_read():
    found: dict[str, set[str]] = {}
    for rel, tree in _sources():
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("dulwich"):
                found.setdefault(rel, set()).add(node.module)
            elif isinstance(node, ast.Import):
                for a in node.names:
                    if a.name.startswith("dulwich"):
                        found.setdefault(rel, set()).add(a.name)
    assert set(found) == {REPO_READER}
    assert found[REPO_READER] <= DULWICH_READS


def test_the_repository_reader_writes_nothing():
    """It opens files read-only, and calls nothing that writes, renames,
    removes, or changes a mode. tests/test_config_repo.py checks the same by
    reading a locked repository and comparing every file before and after."""
    tree = ast.parse((SRC / REPO_READER).read_text(encoding="utf-8"))
    calls = [ast.unparse(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call)]
    assert not FILE_WRITES & set(calls)
    flags = [ast.unparse(n) for n in ast.walk(tree) if isinstance(n, ast.Attribute)
             and isinstance(n.value, ast.Name) and n.value.id == "os" and n.attr.startswith("O_")]
    assert set(flags) <= {"os.O_RDONLY", "os.O_NOFOLLOW", "os.O_NONBLOCK", "os.O_DIRECTORY"}
    assert not any(c.startswith(("httpx", "subprocess", "socket", "urllib")) for c in calls)
    # the folder's path comes from config_backup, the one module that names it
    assert "config_backup.CONFIGS_DIR" in ast.unparse(tree)
    # and dulwich is only ever asked to read
    used = {ast.unparse(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call)}
    assert {"DiskObjectStore", "DiskRefsContainer", "tree_changes", "tree_lookup_path"} <= used
    assert any(c.endswith(".from_raw_string") for c in used)    # dulwich parses what was read
    # every object is read through the bounded reader, never dulwich's store
    # (#357): no store[...] lookups, no Walker, and dulwich's tree functions
    # get the bounded reader, not the store
    assert "Walker" not in used
    assert not [ast.unparse(n) for n in ast.walk(tree) if isinstance(n, ast.Subscript)
                and "store" in ast.unparse(n.value)]
    for n in ast.walk(tree):
        if isinstance(n, ast.Call) and ast.unparse(n.func) in {"tree_changes", "tree_lookup_path"}:
            assert "store" not in ast.unparse(n.args[0]), ast.unparse(n)
    assert not {c for c in used if c.endswith((".add_object", ".add_objects", ".set_symbolic_ref",
                                               ".set_if_equals", ".add_if_new", ".remove_if_equals",
                                               ".pack_loose_objects", ".repack", ".add_pack"))}


def test_the_host_key_reader_writes_nothing_in_the_engines_folder():
    """host_keys.py reads the engine's folder, which it reaches through
    config_backup.CONFIGS_DIR, so the literal-path test above misses it: it
    opens read-only, calls nothing that writes, renames, removes, or changes
    a mode, and reaches the engine only through the requests volume
    (rotation.put_request, in forget)."""
    tree = ast.parse((SRC / "host_keys.py").read_text(encoding="utf-8"))
    calls = [ast.unparse(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call)]
    assert not FILE_WRITES & set(calls)
    flags = {ast.unparse(n) for n in ast.walk(tree) if isinstance(n, ast.Attribute)
             and isinstance(n.value, ast.Name) and n.value.id == "os" and n.attr.startswith("O_")}
    assert flags <= {"os.O_RDONLY", "os.O_NOFOLLOW", "os.O_NONBLOCK", "os.O_DIRECTORY"}
    assert not any(c.startswith(("httpx", "subprocess", "socket", "urllib", "shutil")) for c in calls)
    assert {c for c in calls if c.startswith("os.")} <= {"os.open", "os.close", "os.read", "os.fstat"}
    assert "config_backup.CONFIGS_DIR" in ast.unparse(tree)
    writes = {(f.name, ast.unparse(c.func)) for f in _functions(tree) for c in ast.walk(f)
              if isinstance(c, ast.Call) and ast.unparse(c.func).startswith("rotation.")
              and not ast.unparse(c.func).startswith(("rotation.read_", "rotation.requests_"))}
    assert writes == {("forget", "rotation.put_request")}


# the fingerprints that patchbay saw the config backup engine record (#460):
# the functions that write them, and who calls each one. The poll records
# them; only the signed-in forget route marks them forgotten or expected. A
# page that only reads never writes them.
HOST_KEY_HISTORY_WRITERS = {("host_keys.py", "record"), ("host_keys.py", "forget"),
                            ("host_keys.py", "rename")}     # a renamed device's (#747)
HOST_KEY_HISTORY_CALLERS = {"host_keys.record": {("poll.py", "_config_backup")},
                            "host_keys.rename": {("device_rename.py", "_move_state")},
                            "host_keys.forget": FORGET_ROUTES}


def test_only_the_poll_and_the_forget_route_write_the_host_key_history():
    trees = dict(_sources())
    writers = {(rel, f.name) for rel, tree in trees.items() for f in _functions(tree)
               for n in ast.walk(f) if isinstance(n, ast.Constant) and isinstance(n.value, str)
               and "host_key_history" in n.value
               and re.search(r"\b(INSERT|UPDATE|DELETE|REPLACE|DROP|ALTER)\b", n.value)}
    assert writers == HOST_KEY_HISTORY_WRITERS
    # the table's name: in its schema, and in host_keys.py alone
    assert {rel for rel, tree in trees.items() for n in ast.walk(tree)
            if isinstance(n, ast.Constant) and isinstance(n.value, str)
            and "host_key_history" in n.value} == {"db.py", "host_keys.py"}
    # host_keys reaches every other module as `host_keys`, never by a name
    # imported from it or another alias, so the callers below are all of them
    for rel, tree in trees.items():
        for n in ast.walk(tree):
            if isinstance(n, ast.ImportFrom):
                assert n.module not in ("host_keys", "patchbay.host_keys"), rel
                assert all(a.asname in (None, "host_keys") for a in n.names
                           if a.name == "host_keys"), rel
            elif isinstance(n, ast.Import):
                assert not any(a.name.endswith("host_keys") for a in n.names), rel
    # every mention of each writer, called or passed along
    for func, callers in HOST_KEY_HISTORY_CALLERS.items():
        assert {(rel, f.name) for rel, tree in trees.items() for f in _functions(tree)
                for n in ast.walk(f) if isinstance(n, ast.Attribute)
                and ast.unparse(n) == func} == callers, func
    # a forget request's `expect` (#460): the engine records only that key,
    # and only through the filter that declines every other one: known_hosts
    # is written from `lines`, which grows in one place, after the filter
    hostkeys = (Path(__file__).resolve().parents[1] / "images" / "config-backup"
                / "hostkeys.rb").read_text(encoding="utf-8")
    code = "\n".join(ln for ln in hostkeys.splitlines() if not ln.lstrip().startswith("#"))
    assert "got = expected_only(got, due)\n    lines.concat(got)" in code
    assert re.findall(r"\blines\s*(?:\.(?:concat|push|append|unshift|insert|prepend|replace)\b|<<|\+=|\|=)",
                      code) == ["lines.concat"]
    assert re.findall(r"write\(@known, ([^,]+),", code) == ["lines.map { |l| \"#{l}\\n\" }.join"]


# --- adoption (#359, ADR-0007) ------------------------------------------------

def test_adoption_only_reads_the_engine():
    """Adoption reads the monitoring engine's device list with one GET, the
    poll's own read, whoever runs the engine, and writes nothing there. It
    doesn't import devices.py, whose writes are the managed engine's."""
    trees = dict(_sources())
    tree = trees["adopt.py"]
    calls = [ast.unparse(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call)
             and isinstance(n.func, ast.Attribute) and n.func.attr in WRITE_VERBS | {"get"}
             and ast.unparse(n.func.value) == "client"]
    assert calls == ["client.get"]
    assert re.fullmatch(PATHS["librenms"], "/api/v0/devices")
    assert 'API = "/api/v0/devices"' in (SRC / "adopt.py").read_text(encoding="utf-8")
    assert not _imports_of(tree, "devices")
    assert "Depends(_adopt_form)" in ast.unparse(_function(trees["web.py"], "devices_adopt_engine"))


def test_nothing_reads_a_hand_written_router_db_or_config():
    """#470: adoption from a hand-written router.db is gone, and with it the
    only parser of a file that patchbay didn't write. adopt.py doesn't touch
    the config backup engine's folder; config_backup.py reads the files only
    to compare their first line with MARK and to copy them whole
    (`_ours`, `_keep`); config_repo.py reads router.db only when it is
    patchbay's."""
    trees = dict(_sources())
    assert not _imports_of(trees["adopt.py"], "config_backup")
    for rel, tree in trees.items():
        names = {n.name for n in ast.walk(tree)
                 if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        assert not names & {"hand_written", "backup_plan", "list_rows", "list_format",
                            "config_fields"}, rel
    # config_backup reads the engine's files into `have`, and hands them only
    # to the MARK check and the byte copy, or compares them with its own
    for node in ast.walk(trees["config_backup.py"]):
        if isinstance(node, ast.Call):
            used = [a for a in [*node.args, *(k.value for k in node.keywords)]
                    if "have[" in ast.unparse(a) and not isinstance(a, ast.Call)]
            # (all(): the comparison with its own files)
            assert not used or ast.unparse(node.func) in ("_ours", "_keep", "all"), ast.unparse(node)
            if isinstance(node.func, ast.Attribute):
                assert "have" not in ast.unparse(node.func.value), ast.unparse(node)
    nodes = ast.unparse(next(n for n in ast.walk(trees["config_repo.py"])
                             if isinstance(n, ast.FunctionDef) and n.name == "_nodes"))
    assert nodes.index("config_backup._ours(listed)") < nodes.index("_list(listed)")


def test_adoption_sends_one_get_to_a_librenms_you_run(clean_env, monkeypatch):
    from patchbay import adopt

    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _answer("librenms", request)

    real = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda *a, **k: real(
        *a, **{**k, "transport": httpx.MockTransport(handler)}))
    for k, v in ENV["librenms"].items():
        clean_env.setenv(k, v)
    assert adopt.read_engine(load_settings())
    assert [(r.method, r.url.path) for r in seen] == [("GET", "/api/v0/devices")]
    _assert_reads("librenms", seen)
