"""TP-Link Omada SDN controller collector.

Auth: an Open API application (client credentials). GET /api/info gives the
controller id; POST /openapi/authorize/token exchanges the client id/secret
for an access token, sent as ``Authorization: AccessToken=<token>`` (a bare
prefix, not ``Bearer``). Every grid endpoint requires ``page`` and
``pageSize``; a non-zero ``errorCode`` envelope raises rather than reading as
an empty listing.

Devices (EAPs and switches; gateways are skipped) land as patchbay devices; switch ports
and AP wired uplinks as interfaces with rates from cumulative counters;
LLDP neighbors and controller topology as links; clients as endpoints,
address sightings, and (wired) fdb rows; LAN networks/profiles and the ES
switch's authoritative network overview as VLAN membership. Per-device
topology client lists are authoritative for host placement (switch port,
AP/SSID); /clients supplies identity, IP and wired-AP port labels. Wired
switch clients are written as identity + fdb only so normalize places
them; the site topology materializes opaque 32-hex STP bridge nodes as
unmanaged-switch devices. Read-only: the only POST is the token exchange.
Config history is composed from controller intent GETs into normalized,
redacted JSON documents in ``config_revisions``.

Link source tier: links relayed by the controller (LLDP neighbors, AP
wired-uplink, and topology) all use ``omada``, the same trust tier as UniFi's
controller-relayed discovery. A switch that LibreNMS also polls therefore
shows one cable, matched to its device-level ``lldp`` row under the
CONTROLLER tier instead of a second ``lldp`` row.

AP interface naming: Omada hardware port labels (``ETH0``..``ETH3``) are
metadata, not interface names; the SNMP/LibreNMS name is the identity. On
the MediaTek MT7530 wall models (EAP235-Wall, EAP615-Wall) Omada's ``ETH0``
uplink maps to ``eth0.1`` and ``ETH1``..``ETH3`` to ``eth0.2``..``eth0.4``;
EAP615's unused ``eth1`` netdev is ignored. EAP225-Outdoor's single physical
port is ``eth0``. Unknown models map ``ETHn`` to ``eth0.(n+1)`` (the AP's
internal switch VLAN subinterfaces), and only fall back to matching the base
MAC to an existing physical ``ethN`` (prefer ``eth0``, then ``br0``) when the
controller has no port list to name them. ``wired-uplink.port`` is unreliable
and never names an interface; ``uplinkMac`` is the remote end. AP uplink
speed takes the linked switch port's negotiated speed over the AP's cached
``wired-uplink.linkSpeed``.

AP ports: ``GET .../aps/{apMac}/ports`` (``getApPortList``) returns every
physical Ethernet port except the uplink (``ETH0`` is the back PoE-in port and
is never listed; wall models return ``ETH1``..``ETH3``, single-port models
like EAP225-Outdoor return an empty list). A successful read is the AP's port
set: each port's ``status``, ``linkStatus`` and ``linkSpeed`` become
``admin_status``, ``oper_status`` and ``speed_bps``, and Omada downlinks the
list no longer holds retire. An unsupported endpoint (``-1600``) keeps the
evidence logic (port VLANs, wired clients) and seeds the known model's ports
identity only; a failed read leaves the ports as they are and stores no
config revision. Rates and PoE stay SNMP/LibreNMS's: the port list's
``rxBytes``/``txBytes`` and PoE fields are not stored.

Switch port naming: LibreNMS's name for the port number wins, whatever its
spelling (``port1``, ``gigabitEthernet 1/0/1``), then Omada's label, or
``Port{n}`` for a label that two ports of the switch share. A label that
isn't the name goes in the description. The far end that LLDP or the topology
gives (``3``, ``gigabitEthernet 1/0/3``) becomes the far switch's own name.

Only a port that LibreNMS has seen counts as its name. A name that this
collector wrote itself, before LibreNMS knew the device or before a new
label, is retired once a full read writes the port under another one.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from typing import Any
from urllib.parse import quote, urlparse

import httpx

from .. import db, limits, source_kinds
from ..config import Settings
from ..sources import SOURCES
from . import register

NAME = "omada"
DEFAULT_SITE = "Default"
PAGE_SIZE = 100
MAX_PAGES = 200
MAX_ELAPSED_S = 1800

# linkSpeed / speed enums in the Open API (1=10M, 2=100M, 3=1G, ...)
SPEED_BPS = {
    1: 10_000_000,
    2: 100_000_000,
    3: 1_000_000_000,
    4: 2_500_000_000,
    5: 5_000_000_000,
    6: 10_000_000_000,
    7: 25_000_000_000,
    8: 40_000_000_000,
    9: 100_000_000_000,
}
DEVICE_STATUS = {0: "down", 1: "up"}
DEVICE_ROLES = {"ap": "ap", "switch": "switch", "gateway": "router", "router": "router"}

DEFAULT_SITE_NAME = "Default"
COUNTER_STATE_KEY = "omada_port_counters"
SAMPLED_STATE_KEY = "omada_rate_sampled"
CONTROLLER_STATE_KEY = "omada_controller"
MIN_SAMPLE_GAP_S = 30

_MACISH = re.compile(r"^[0-9a-f]{2}([ :.-][0-9a-f]{2}){5}$", re.IGNORECASE)
# Omada reports an STP-discovered bridge as an opaque 32-hex id, not a MAC.
_STP_BRIDGE_ID = re.compile(r"^[0-9a-f]{32}$")

# The controller answers an unsupported path with HTTP 200 and this errorCode;
# an expired/refused token or lacking permission must fail the poll instead.
_UNSUPPORTED_ERR = -1600
_AUTH_ERRS = frozenset({-44112, -1007, -7131, -44106})

# Config snapshots keep an explicit allowlist of fields, not everything except
# a few live ones: a firmware update adding a live field must not start a
# config-change alert. Lists are canonicalized before storage.
# The live controller reports volatile values (auto channel/txPower, PoE,
# counters, uptime) in the same objects as intent; keep those out.
_GENERAL_CONFIG_FIELDS = frozenset({
    "name", "ledSetting", "wifiControlEnable", "rssiLedSettings", "tagIds",
    "rememberDevice", "gpsEnable", "location", "disableHwReset", "jumboEnable",
    "remember", "supportPowerAlert", "powerAlertEnable",
})
_RADIO_BAND_FIELDS = frozenset({
    "radioSetting2g", "radioSetting5g", "radioSetting5g1", "radioSetting5g2",
    "radioSetting6g",
})
# channel/freq/txPower/channelRange/channelLimitEnable follow the AP's live
# auto-channel and auto-power changes; they are not an operator edit.
_RADIO_SETTING_FIELDS = frozenset({
    "radioEnable", "channelWidth", "txPowerLevel", "wirelessMode",
    "autoSwitchOffWifi", "autoSwitchOffWifiInterval", "rrmType", "interTimeStamp",
})
_VLAN_CONFIG_FIELDS = frozenset({
    "mode", "lanNetworkId", "bridgeVlan", "mvlanSetting", "voipVlanSetting",
})
_MVLAN_FIELDS = frozenset({"mode", "lanNetworkId", "bridgeVlan"})
_VOIP_VLAN_FIELDS = frozenset({
    "mode", "lanNetworkId", "voipBridgeVlan", "ipType", "ip", "ipMask",
    "ipGateway", "ipDns1", "ipDns2",
})
_PORT_CONFIG_FIELDS = frozenset({
    "port", "oswStandPort", "standardPort", "configStack", "configMlagPeerLink",
    "configMlagDad", "portName", "switchMac", "switchName", "switchType", "site",
    "tagIds", "disable", "type", "networkMode", "nativeNetworkId",
    "networkTagsSetting", "profileId", "profileName", "profileOverrideEnable",
    "profileType", "lagSetting", "stackId", "stackName", "nativeBridgeVlan",
    "tagName", "madUsed", "stackPortsGroupIndex", "unit",
})
_PORT_VLAN_FIELDS = frozenset({"localVlanId", "nativePorts", "untagPorts", "tagPorts"})
_OVERVIEW_FIELDS = frozenset({
    "id", "name", "vlan", "nativePorts", "untaggedPorts", "taggedPorts",
})
# Site sets are filtered from live 6.3.x objects: controller-internal ids and
# derived flags (exist*, dhcpServerNum, resource, state) stay out, and nested
# settings keep only their stable fields.
_LAN_NETWORK_FIELDS = frozenset({
    "id", "name", "purpose", "primary", "allLan", "application", "deviceType",
    "vlanType", "vlan", "gatewaySubnet", "subnetOverride", "subnetOverrideEnable",
    "dhcpSettings", "dhcpv6Guard", "dhcpGuard", "dhcpL2RelayEnable",
    "igmpSnoopEnable", "fastLeaveEnable", "mldSnoopEnable", "portal",
    "accessControlRule", "rateLimit", "isolation", "arpDetectionEnable",
    "lanNetworkIpv6Config",
})
_LAN_NETWORK_NESTED = {
    "dhcpSettings": frozenset({"enable", "ipRangeStart", "ipRangeEnd",
                               "ipRangePool", "options"}),
    "dhcpv6Guard": frozenset({"enable"}),
    "dhcpGuard": frozenset({"enable"}),
    "lanNetworkIpv6Config": frozenset({"enable", "proto"}),
}
_LAN_PROFILE_FIELDS = frozenset({
    "id", "name", "type", "flag", "prohibitModify", "vlanConfigEnable",
    "networkTagsSetting", "nativeNetworkId", "tagNetworkIds", "untagNetworkIds",
    "esEnableTaggedNetworkIds", "voiceNetworkEnable", "voiceDscpEnable",
    "poe", "dot1x", "portIsolationEnable", "lldpMedEnable", "topoNotifyEnable",
    "bandWidthCtrlType", "dot1pPriority", "spanningTreeEnable",
    "spanningTreeSetting", "loopbackDetectEnable", "loopbackDetectVlanBasedEnable",
    "eeeEnable", "flowControlEnable", "trustMode", "bandCtrl",
    "dhcpL2RelaySettings", "stormCtrl", "fastLeaveEnable", "igmpFastLeaveEnable",
    "mldFastLeaveEnable",
})
_LAN_PROFILE_NESTED = {
    "bandCtrl": frozenset({"egressEnable", "egressLimit", "egressUnit",
                           "ingressEnable", "ingressLimit", "ingressUnit"}),
    "dhcpL2RelaySettings": frozenset({"enable"}),
    "spanningTreeSetting": frozenset({
        "bpduFilter", "bpduForward", "bpduProtect", "edgePort", "extPathCost",
        "instanceEnable", "instances", "intPathCost", "loopProtect", "mcheck",
        "p2pLink", "priority", "rootProtect", "tcGuard",
    }),
    "stormCtrl": frozenset({
        "action", "broadcast", "broadcastEnable", "multicast",
        "multicastEnable", "rateMode", "recoverTime", "unknownUnicast",
        "unknownUnicastEnable",
    }),
}
_WLAN_FIELDS = frozenset({"wlanId", "name", "primary", "clone"})
_SSID_FIELDS = frozenset({
    "id", "ssidId", "name", "band", "autoWanAccess", "guestNetEnable",
    "security", "broadcast", "vlanEnable", "vlanId", "vlanPoolIds",
    "vlanSetting", "pskSetting", "mloEnable", "pmfMode", "enable11r",
    "apGroupIds", "bandSteer", "clientRateLimit", "ssidRateLimit",
    "deviceType", "chooseDevices", "dhcpOption82", "loadBalance", "macFilter",
    "multiCast", "prohibitWifiShare", "rateControl", "wifiCallingEnable",
    "wlanSchedule", "ssidEnable",
})
_SSID_NESTED = {
    # channelUtil is a live radio statistic.
    "multiCast": frozenset({"multiCastEnable", "ipv6CastEnable",
                            "arpCastEnable", "filterEnable"}),
}
# Extra secret names for db.save_config (config_document covers password/psk/
# auth/token/key names and name/value pairs itself). `options` are DHCP's: any
# of them can carry a password, and only its number says what it holds.
CONFIG_SECRET_FIELDS = ("voucherCode", "accessCode", "pinCode", "options")


class OmadaError(RuntimeError):
    """The controller answered with an error envelope."""

    def __init__(self, message: str, code: Any = None) -> None:
        super().__init__(message)
        self.code = code


class UnknownSite(OmadaError):
    """The configured site name is not on the controller."""


class MultipleSites(OmadaError):
    """No site was configured and the controller has no Default site."""


class _Failed:
    """An optional read failed (not merely unsupported); keep old data and do
    not store a config revision for the device this poll."""

    def __bool__(self) -> bool:
        return False

    def __repr__(self) -> str:
        return "FAILED"


FAILED = _Failed()


def _rows(value: Any) -> list:
    return value if isinstance(value, list) else []


def _filter_config(value: Any, fields: frozenset[str],
                   nested: dict[str, frozenset[str]] | None = None) -> dict | None:
    """Keep only the named config fields from a controller object, filtering
    named nested objects one level down as well."""
    if not isinstance(value, dict):
        return None
    out = {}
    for k in sorted(fields):
        if k not in value:
            continue
        v = value[k]
        if nested and k in nested:
            v = _filter_config(v, nested[k])
        out[k] = v
    return out


def _radio_config(value: Any) -> dict | None:
    if not isinstance(value, dict):
        return None
    out = {}
    for band in sorted(k for k in value if k in _RADIO_BAND_FIELDS):
        setting = value[band]
        if isinstance(setting, dict):
            out[band] = _filter_config(setting, _RADIO_SETTING_FIELDS)
    return out or None


def _vlan_config(value: Any) -> dict | None:
    out = _filter_config(value, _VLAN_CONFIG_FIELDS)
    if out is None:
        return None
    for sub, fields in (("mvlanSetting", _MVLAN_FIELDS),
                        ("voipVlanSetting", _VOIP_VLAN_FIELDS)):
        if sub in out:
            out[sub] = _filter_config(out[sub], fields)
    return out or None


def _port_vlans_config(value: Any) -> list | None:
    if not isinstance(value, list):
        return None
    rows = [_filter_config(row, _PORT_VLAN_FIELDS) for row in value
            if isinstance(row, dict)]
    return rows or None


def _overview_config(value: Any) -> list | None:
    if not isinstance(value, list):
        return None
    rows = [_filter_config(row, _OVERVIEW_FIELDS) for row in value
            if isinstance(row, dict)]
    return rows or None


def _lan_network_config(value: Any) -> dict | None:
    return _filter_config(value, _LAN_NETWORK_FIELDS, _LAN_NETWORK_NESTED)


def _lan_profile_config(value: Any) -> dict | None:
    return _filter_config(value, _LAN_PROFILE_FIELDS, _LAN_PROFILE_NESTED)


def _lan_network_rows(networks: list) -> list[dict] | None:
    """The LAN networks, with `dhcpSettings` under another name: beside a key
    that ends in `setting`, a secret (the DHCP options in it) would make
    config_document hide the whole network."""
    rows = _config_rows(networks, _LAN_NETWORK_FIELDS, _LAN_NETWORK_NESTED)
    for row in rows or []:
        if "dhcpSettings" in row:
            row["dhcp_config"] = row.pop("dhcpSettings")
    return rows


def _wlan_config(value: Any) -> dict | None:
    return _filter_config(value, _WLAN_FIELDS)


def _ssid_config(value: Any) -> dict | None:
    out = _filter_config(value, _SSID_FIELDS, _SSID_NESTED)
    if out is None:
        return None
    if "pskSetting" in out:
        # config_document hides an object beside a key ending in `setting`;
        # keep the passphrase as its own secret field so the SSID stays legible.
        out["psk"] = out.pop("pskSetting")
    if "vlanSetting" in out:
        out["vlan_config"] = out.pop("vlanSetting")
    return out


def _config_rows(value: Any, fields: frozenset[str],
                 nested: dict[str, frozenset[str]] | None = None,
                 key: str = "id") -> list[dict] | None:
    if not isinstance(value, list):
        return None
    rows = []
    for row in value:
        if not isinstance(row, dict):
            continue
        filtered = _filter_config(row, fields, nested)
        if filtered is not None:
            rows.append(filtered)
    return sorted(rows, key=lambda r: str(r.get(key) or ""))


def _canonical_config(value: Any) -> Any:
    """Sort object keys and lists so a controller returning the same config
    in another order does not store a new revision."""
    if isinstance(value, dict):
        return {str(k): _canonical_config(value[k])
                for k in sorted(value, key=lambda x: str(x))}
    if isinstance(value, list):
        items = [_canonical_config(v) for v in value]
        return sorted(items, key=lambda v: json.dumps(
            v, sort_keys=True, ensure_ascii=False, default=str))
    return value


def _mac(value: Any) -> str:
    """Normalize a controller MAC (``AA-BB-CC-DD-EE-FF``) to patchbay's
    lowercase colon form."""
    if not value:
        return ""
    text = str(value).strip().lower().replace("-", ":")
    digits = re.sub(r"[^0-9a-f]", "", text)
    if len(digits) == 12 and not re.fullmatch(r"[0-9a-f]{2}(:[0-9a-f]{2}){5}", text):
        return ":".join(digits[i:i + 2] for i in range(0, 12, 2))
    return text


def _speed_bps(value: Any) -> int | None:
    try:
        return SPEED_BPS.get(int(value))
    except (TypeError, ValueError):
        return None


def _uptime_s(text: Any) -> int | None:
    """Parse Omada's uptime string, such as ``"3day(s) 4h 5m 6s"``."""
    if isinstance(text, (int, float)) and text >= 0:
        return int(text)
    if not isinstance(text, str):
        return None
    total = 0
    for number, unit in re.findall(r"(\d+)\s*([a-zA-Z]+)(?:\(s\))?", text):
        word = unit.lower()
        if word.startswith("d"):
            total += int(number) * 86400
        elif word.startswith("h"):
            total += int(number) * 3600
        elif word.startswith("m"):
            total += int(number) * 60
        elif word.startswith("s"):
            total += int(number)
    return total or None


def _envelope(response: httpx.Response, what: str) -> Any:
    response.raise_for_status()
    try:
        body = response.json()
    except ValueError:
        raise OmadaError(f"{what}: the answer is not JSON") from None
    if not isinstance(body, dict):
        raise OmadaError(f"{what}: unexpected answer shape")
    code = body.get("errorCode")
    if code != 0:
        raise OmadaError(f"{what}: errorCode={code} {body.get('msg', '')}".rstrip(), code)
    return body.get("result")


def authenticate(client: httpx.Client, settings: Settings) -> tuple[str, str, dict, str]:
    """Return (base URL, omadacId, /api/info result, access token)."""
    base = settings.omada_url.rstrip("/")
    info = _envelope(client.get(f"{base}/api/info"), "api/info")
    if not isinstance(info, dict) or not info.get("omadacId"):
        raise OmadaError("api/info: no omadacId in the answer")
    omadac_id = str(info["omadacId"])
    token_response = client.post(
        f"{base}/openapi/authorize/token",
        params={"grant_type": "client_credentials"},
        json={
            "client_id": settings.omada_client_id,
            "client_secret": settings.omada_client_secret,
            "omadacId": omadac_id,
        },
    )
    result = _envelope(token_response, "authorize/token")
    token = result.get("accessToken") if isinstance(result, dict) else None
    if not token:
        raise OmadaError("authorize/token: no accessToken in the answer")
    return base, omadac_id, info, str(token)


class _Api:
    """Small read-only Open API client for one site."""

    def __init__(self, client: httpx.Client, base: str, omadac_id: str,
                 token: str, site: str) -> None:
        self.client = client
        self.base = base
        self.omadac_id = omadac_id
        self.site = site
        self.headers = {
            "Accept": "application/json",
            "Authorization": f"AccessToken={token}",
        }

    def _site(self, version: int, suffix: str) -> str:
        return (f"/openapi/v{version}/{quote(self.omadac_id, safe='')}"
                f"/sites/{quote(self.site, safe='')}/{suffix}")

    def _root(self, version: int, suffix: str) -> str:
        return f"/openapi/v{version}/{quote(self.omadac_id, safe='')}/{suffix}"

    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        url = f"{self.base}{path}"
        for attempt in range(3):
            response = self.client.get(url, headers=self.headers, params=params)
            if response.status_code == 429 and attempt < 2:
                time.sleep(0.5 * (attempt + 1))
                continue
            return _envelope(response, f"GET {path}")
        raise OmadaError(f"GET {path}: rate limited")           # pragma: no cover

    def try_get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        """An optional read: only an unsupported path is None. A refused or
        expired token fails the poll; any other refusal, and an answer without
        a result, is FAILED, so callers keep old data and store no config
        revision. Transport errors raise."""
        try:
            result = self.get(path, params)
            return FAILED if result is None else result
        except OmadaError as e:
            if e.code == _UNSUPPORTED_ERR:
                return None
            if e.code in _AUTH_ERRS:
                raise
            return FAILED
        except httpx.HTTPStatusError as e:
            if e.response.status_code in (401, 403):
                raise
            return FAILED

    def grid(self, path: str, *, page_size: int = PAGE_SIZE,
             params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        page = 1
        while page <= MAX_PAGES:
            query: dict[str, Any] = {"page": page, "pageSize": page_size}
            if params:
                query.update(params)
            result = self.get(path, params=query)
            if not isinstance(result, dict) or not isinstance(result.get("data"), list):
                raise OmadaError(f"{path}: grid answer carried no data list")
            data = result["data"]
            rows.extend(row for row in data if isinstance(row, dict))
            total = result.get("totalRows")
            try:
                total_n = int(total) if total is not None else None
            except (TypeError, ValueError):
                total_n = None
            if not data:
                if total_n is not None and len(rows) < total_n:
                    raise OmadaError(
                        f"{path}: page {page} came back empty before totalRows={total_n}")
                return rows
            if ((total_n is not None and len(rows) >= total_n)
                    or (total_n is None and len(data) < page_size)):
                return rows
            page += 1
        return rows

    def try_grid(self, path: str, *, page_size: int = PAGE_SIZE,
                 params: dict[str, Any] | None = None) -> Any:
        try:
            return self.grid(path, page_size=page_size, params=params)
        except OmadaError as e:
            if e.code == _UNSUPPORTED_ERR:
                return None
            if e.code in _AUTH_ERRS:
                raise
            return FAILED
        except httpx.HTTPStatusError as e:
            if e.response.status_code in (401, 403):
                raise
            return FAILED

    def try_list(self, path: str, params: dict[str, Any] | None = None) -> Any:
        """A list, None when unsupported, or FAILED when the read failed."""
        result = self.try_get(path, params=params)
        if isinstance(result, list):
            return result
        return result


def resolve_site(api: _Api, wanted: str | None) -> tuple[str, str]:
    """Resolve the configured site name (or id) to the controller's siteId.
    With no site configured, a sole site is picked automatically, else one
    named Default; several with no Default is an error asking for Settings."""
    rows = api.grid(api._root(1, "sites"), page_size=PAGE_SIZE)
    sites = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        sid = str(row.get("siteId") or row.get("id") or "")
        name = str(row.get("name") or row.get("siteName") or "")
        if sid:
            sites.append((sid, name))
    if not sites:
        raise UnknownSite("sites: the answer lists no site")
    if wanted and wanted.strip():
        key = wanted.strip().casefold()
        for sid, name in sites:
            if name.casefold() == key or sid.casefold() == key:
                return sid, name or sid
        raise UnknownSite(f"sites: no site named {wanted.strip()!r}")
    if len(sites) == 1:
        return sites[0][0], sites[0][1] or sites[0][0]
    for sid, name in sites:
        if name.casefold() == DEFAULT_SITE_NAME.casefold():
            return sid, name
    raise MultipleSites("sites: more than one site; set the site on the Omada source")


def probe(client: httpx.Client, settings: Settings) -> None:
    """Test connection: authenticate and resolve the site list."""
    base, omadac_id, _, token = authenticate(client, settings)
    api = _Api(client, base, omadac_id, token, "")
    resolve_site(api, settings.omada_site)


def _load_state(conn: sqlite3.Connection, key: str) -> dict[str, Any]:
    try:
        value = json.loads(db.get_state(conn, key) or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _due(prev: dict, now_ts: float, key: str, seen: dict) -> bool:
    last = prev.get(key)
    if isinstance(last, (int, float)) and 0 <= now_ts - last < MIN_SAMPLE_GAP_S:
        seen[key] = last
        return False
    seen[key] = now_ts
    return True


def _deltas(prev: dict, now_ts: float, key: str, cur: list[Any],
            seen: dict) -> tuple[int | None, int | None, float | None,
                                  float | None, float | None, float | None]:
    """Per-second rates from cumulative counters: in/out bytes -> bit rates,
    and in/out errors and discards -> events per second. None for the first
    sight, a negative delta (wrap/restart), a bad elapsed time, or a missing
    counter. Remembers this poll's counters in ``seen``."""
    seen[key] = [now_ts, *cur]
    old = prev.get(key)
    if not isinstance(old, list) or len(old) != 7:
        return None, None, None, None, None, None
    elapsed = now_ts - old[0]
    if elapsed <= 0 or elapsed > MAX_ELAPSED_S:
        return None, None, None, None, None, None
    out: list[Any] = []
    for index, (before, after) in enumerate(zip(old[1:], cur, strict=True)):
        if before is None or after is None:
            out.append(None)
            continue
        try:
            delta = after - before
        except TypeError:
            out.append(None)
            continue
        if delta < 0:
            out.append(None)
        elif index < 2:
            out.append(int(delta * 8 / elapsed))
        else:
            out.append(delta / elapsed)
    return tuple(out)  # type: ignore[return-value]


def _save_config(conn: sqlite3.Connection, settings: Settings, device: str,
                 document: dict, message: str) -> bool:
    """Store an allowlisted snapshot through db.save_config (which redacts,
    deduplicates and trims), with canonical list order first."""
    return db.save_config(
        conn, source=NAME, device=device, document=_canonical_config(document),
        keep=settings.config_keep, message=message, author=NAME,
        secrets=CONFIG_SECRET_FIELDS,
    )


def _port_config(port: dict) -> dict:
    """The port settings from an overview row, as an allowlist of config
    fields: live status, counters, PoE draw and power state are excluded."""
    return _filter_config(port, _PORT_CONFIG_FIELDS) or {}


def _port_number_from_name(name: str) -> int | None:
    """The port number an interface name encodes: port3, Ethernet1,
    gigabitEthernet 1/0/3, Gi1/0/3, ge-0/0/3, 1/0/3."""
    text = name.strip()
    m = re.fullmatch(r"(?:port|p)[ _-]?(\d+)", text, re.IGNORECASE)
    if m:
        return int(m.group(1))
    m = re.fullmatch(r"(?:[A-Za-z][A-Za-z ._-]*)?\s*\d+(?:\s*/\s*\d+)+", text)
    if m:
        return int(re.findall(r"\d+", text)[-1])
    m = re.fullmatch(r"(?:[A-Za-z][A-Za-z -]*)?ethernet[ _-]?(\d+)", text, re.IGNORECASE)
    if m:
        return int(m.group(1))
    return None


def _switch_port_names(ports: list[dict],
                       existing: dict[str, str | None]) -> dict[int, str]:
    """Port number -> interface name. A duplicated display label (two ports
    named "Camera") falls back to Port{n}; an existing SNMP/LibreNMS name
    that encodes the same port number wins, then Omada's spelling."""
    labels: dict[int, str] = {}
    counts: dict[str, int] = {}
    for port in ports:
        try:
            pnum = int(port.get("port"))
        except (TypeError, ValueError):
            continue
        label = _port_name(port)
        labels[pnum] = label
        counts[label.casefold()] = counts.get(label.casefold(), 0) + 1
    fold = {name.casefold(): name for name in existing}
    by_number: dict[int, list[str]] = {}
    for name in existing:
        number = _port_number_from_name(name)
        if number is not None:
            by_number.setdefault(number, []).append(name)
    out: dict[int, str] = {}
    for pnum, label in labels.items():
        chosen = f"Port{pnum}" if counts[label.casefold()] > 1 else label
        numbered = by_number.get(pnum, [])
        found = numbered[0] if len(numbered) == 1 else fold.get(chosen.casefold())
        out[pnum] = found or chosen
    return out


def _switch_far_port(remote_mac: str, remote_port: Any,
                     port_name_by_num: dict[tuple[str, int], str]) -> str:
    """Resolve an LLDP/topology far port (3, gigabitEthernet 1/0/3, Port3)
    to the switch's own interface name, falling back to Port{n}."""
    if remote_port is None or remote_port == "":
        return "?"
    if isinstance(remote_port, (int, float)):
        pnum = int(remote_port)
    else:
        text = str(remote_port).strip()
        if not text or _MACISH.fullmatch(text):
            return "?"
        pnum = int(text) if text.isdigit() else _port_number_from_name(text)
        if pnum is None:
            return text
    return port_name_by_num.get((remote_mac, pnum), f"Port{pnum}")


def _controller_role(controller: dict) -> str | None:
    """The Omada controller is management plane, not a network node; only
    controllerType 12 (ER7212PC) is a router with an embedded controller."""
    try:
        return "router" if int(controller.get("controllerType")) == 12 else None
    except (TypeError, ValueError):
        return None


def _client_name(device: dict) -> str:
    return device.get("name") or device.get("mac") or device.get("sn") or "omada-client"


def _port_name(port: dict) -> str:
    number = port.get("port")
    return port.get("portName") or (f"Port{number}" if number is not None else "?")


# The AP models whose internal switch exposes each physical Ethernet port as a
# VLAN subinterface on the CPU trunk (MT7530-style). Omada's hardware labels
# ETH0..ETH3 (ETH0 = PoE-in/uplink) map to eth0.1..eth0.4; the SNMP names stay
# authoritative (see the module docstring). EAP615's unused eth1 netdev is ignored.
# Sources for the layout and the controller's own port list:
# - Open API port list: GET /openapi/v1/{omadacId}/sites/{siteId}/aps/{apMac}/ports
#   (getApPortList, schema ApPortListOpenApiVO; returns the downlinks ETH1..ETHn,
#   never the ETH0 uplink; an empty list means the model has no downlink ports)
#   https://github.com/Tohaker/omada-go-sdk/blob/main/omada/api/openapi.yaml
#   https://github.com/Tohaker/omada-go-sdk/blob/main/omada/docs/APAPI.md#getapportlist
#   https://omada-northbound-docs.tplinkcloud.com/
# - Datasheets: 1x uplink + 3x downlink Gigabit ports on the wall models
#   https://www.tp-link.com/us/business-networking/omada-sdn-access-point/eap615-wall/v1/
#   https://www.omadanetworks.com/us/business-networking/omada-wifi-wall-plate/eap235-wall/
#   https://static.tp-link.com/upload/product-overview/2022/202204/20220406/EAP%20Datasheet.pdf
AP_PORT_MAPS: dict[str, dict[str, str]] = {
    "EAP235-Wall": {"ETH0": "eth0.1", "ETH1": "eth0.2",
                   "ETH2": "eth0.3", "ETH3": "eth0.4"},
    "EAP615-Wall": {"ETH0": "eth0.1", "ETH1": "eth0.2",
                   "ETH2": "eth0.3", "ETH3": "eth0.4"},
}
AP_SINGLE_PORT_MODELS = {"EAP225-Outdoor"}
AP_IGNORED_INTERFACES = {"EAP615-Wall": {"eth1"}}


def _ap_model_key(device: dict) -> str | None:
    text = " ".join(str(device.get(k) or "")
                    for k in ("modelName", "model", "showModel")).lower()
    for key in (*AP_PORT_MAPS, *AP_SINGLE_PORT_MODELS):
        if key.lower() in text:
            return key
    return None


def _ap_port_context(device: dict, existing: dict[str, str | None],
                     port_labels: list[str] | None = None) -> dict[str, Any]:
    """Resolve Omada's AP hardware port labels to SNMP interface names.
    Known models follow their table; every other multi-port AP uses the
    ETHn -> eth0.(n+1) mapping when the controller's port list names its
    ports (or SNMP already has eth0.x interfaces). Only a AP whose ports
    nothing named (no port list, no eth0.x) falls back to matching the base
    MAC to the existing physical eth interface (prefer eth0, fallback br0).
    `port_labels` is the labels of the controller's port list when it was
    read: a list (empty for a single-port model), or None when unsupported."""
    model = _ap_model_key(device)
    ignored = set(AP_IGNORED_INTERFACES.get(model or "", ()))
    if model in AP_SINGLE_PORT_MODELS:
        return {"uplink": "eth0", "port_map": {}, "default": "eth0",
                "ignored": ignored, "existing": {n.lower(): n for n in existing},
                "ordinal": False, "seed": set()}
    if model in AP_PORT_MAPS:
        port_map = dict(AP_PORT_MAPS[model])
        return {"uplink": port_map["ETH0"], "port_map": port_map,
                "default": port_map["ETH0"], "ignored": ignored,
                "existing": {n.lower(): n for n in existing},
                "ordinal": False,
                "seed": set(port_map.values()) - {port_map["ETH0"]}}
    existing_fold = {name.lower(): name for name in existing}
    eth_subs = sorted(n for n in existing_fold if re.fullmatch(r"eth0\.\d+", n))
    if port_labels:
        numbers = {0}
        for label in port_labels:
            m = re.fullmatch(r"ETH(\d+)", str(label).strip().upper())
            if m:
                numbers.add(int(m.group(1)))
        port_map = {f"ETH{n}": f"eth0.{n + 1}" for n in sorted(numbers)}
        return {"uplink": "eth0.1", "port_map": port_map,
                "default": "eth0.1", "ignored": ignored,
                "existing": existing_fold, "ordinal": True, "seed": set()}
    if port_labels is None and eth_subs:
        port_map = {f"ETH{i}": f"eth0.{i + 1}" for i in range(4)}
        return {"uplink": "eth0.1", "port_map": port_map,
                "default": "eth0.1", "ignored": ignored,
                "existing": existing_fold, "ordinal": True, "seed": set()}
    base_mac = _mac(device.get("mac"))
    candidates = [name for name, mac in existing.items()
                  if name.lower() not in ignored
                  and re.fullmatch(r"eth\d+", name, re.IGNORECASE)
                  and _mac(mac) == base_mac]
    if any(n.lower() == "eth0" for n in candidates):
        uplink = next(n for n in candidates if n.lower() == "eth0")
    elif candidates:
        uplink = candidates[0]
    elif "br0" in existing:
        uplink = "br0"
    else:
        uplink = "eth0"
    return {"uplink": uplink, "port_map": {}, "default": uplink,
            "ignored": ignored, "existing": existing_fold,
            "ordinal": False, "seed": set()}


def _ap_resolve_port(ctx: dict[str, Any], label: Any) -> str | None:
    """Map an Omada hardware label or SNMP port name to the AP's canonical
    interface; None for an ignored netdev."""
    if label is None:
        return ctx["default"]
    text = str(label).strip()
    if not text:
        return ctx["default"]
    if _MACISH.fullmatch(text):
        return ctx["uplink"]
    upper = text.upper()
    if text.isupper() and upper in ctx["port_map"]:
        return ctx["port_map"][upper]
    if text.isupper() and re.fullmatch(r"ETH\d+", text):
        if ctx.get("ordinal"):
            return f"eth0.{int(text[3:]) + 1}"
        if ctx["port_map"]:
            return ctx["port_map"].get(text, ctx["default"])
        return ctx["default"]
    lower = text.lower()
    if lower in ctx["ignored"]:
        return None
    if lower == "eth0":
        return ctx["uplink"]
    if re.fullmatch(r"eth0\.\d+", lower):
        return ctx["existing"].get(lower, lower)
    if lower in ctx["existing"]:
        return ctx["existing"][lower]
    return ctx["default"]


def _retire_ports(conn: sqlite3.Connection, device: str, keep: set[str]) -> None:
    """Drop the ports of `device` that this collector wrote under another name,
    and its own links on any port that isn't in `keep`."""
    from ..normalize import canonical_name

    db.retire_interfaces(conn, source=NAME, device=device, keep=keep)
    names = json.dumps([device, canonical_name(device)])
    ports = json.dumps(["?", *sorted(keep)])
    for end in ("a", "b"):
        conn.execute(
            f"DELETE FROM links WHERE source = ? "
            f"AND {end}_device IN (SELECT value FROM json_each(?)) "
            f"AND {end}_interface NOT IN (SELECT value FROM json_each(?))",
            (NAME, names, ports))


def _set_vlan_rows(conn: sqlite3.Connection, seen_vids: set[int],
                   port_rows: list[tuple[str, str, int, int]],
                   device_rows: list[tuple[str, int]],
                   keep_devices: set[str] | frozenset[str] = frozenset()) -> None:
    """Refresh this collector's port_vlans and device_vlans rows, keeping
    the last good rows for devices whose optional read failed."""
    kept_ports: list[tuple] = []
    kept_devices: list[tuple] = []
    for dev in sorted(set(keep_devices)):
        kept_ports += [tuple(r) for r in conn.execute(
            "SELECT device, interface, vid, tagged FROM port_vlans "
            "WHERE source = ? AND device = ?", (NAME, dev))]
        kept_devices += [tuple(r) for r in conn.execute(
            "SELECT device, vid FROM device_vlans WHERE source = ? AND device = ?",
            (NAME, dev))]
    conn.execute("DELETE FROM port_vlans WHERE source = ?", (NAME,))
    conn.executemany(
        "INSERT OR REPLACE INTO port_vlans (device, interface, vid, tagged, source) "
        "VALUES (?, ?, ?, ?, ?)",
        [(dev, iface, int(vid), int(tagged), NAME)
         for dev, iface, vid, tagged in [*port_rows, *kept_ports]],
    )
    conn.execute("DELETE FROM device_vlans WHERE source = ?", (NAME,))
    conn.executemany(
        "INSERT OR IGNORE INTO device_vlans (device, vid, source) VALUES (?, ?, ?)",
        [(dev, int(vid), NAME) for dev, vid in [*device_rows, *kept_devices]],
    )
    if seen_vids:
        conn.execute(
            "DELETE FROM vlans WHERE source = ? "
            "AND vid NOT IN (SELECT value FROM json_each(?)) "
            "AND vid NOT IN (SELECT vid FROM device_vlans) "
            "AND vid NOT IN (SELECT vid FROM port_vlans) "
            "AND vid NOT IN (SELECT vid FROM vnic_vlans)",
            (NAME, json.dumps(sorted(seen_vids))))


class OmadaCollector:
    name = NAME
    kind = source_kinds.CONTROLLER
    title = SOURCES[NAME].title

    def configured(self, settings: Settings) -> bool:
        return bool(settings.omada_url and settings.omada_client_id
                    and settings.omada_client_secret)

    def collect(self, settings: Settings, conn: sqlite3.Connection) -> str:
        notes: list[str] = []

        # ---- fetch phase: every network call before the first write ----
        with limits.poll_client(settings, NAME, timeout=20) as client:
            base, omadac_id, info, token = authenticate(client, settings)
            root = _Api(client, base, omadac_id, token, "")
            site_id, site_name = resolve_site(root, settings.omada_site)
            api = _Api(client, base, omadac_id, token, site_id)

            controller_raw = api.try_get(
                api._root(1, "system/setting/controller-status"))
            site_failed = controller_raw is FAILED
            controller = controller_raw if isinstance(controller_raw, dict) else {}
            devices_result = api.get(api._site(1, "devices/all"))
            if not isinstance(devices_result, list):
                raise OmadaError("devices/all: the answer is not a device list")
            devices = [d for d in devices_result if isinstance(d, dict)]

            switch_ports = api.grid(api._site(1, "switches/ports/overview"),
                                    page_size=200)
            clients = api.grid(api._site(1, "clients"))
            site_topology = api.try_get(api._site(2, "topology"))
            networks = api.grid(api._site(3, "lan-networks"))
            profiles = api.grid(api._site(2, "lan-profiles"))

            network_details: dict[str, Any] = {}
            for network in networks:
                nid = network.get("id")
                if nid:
                    detail = api.try_get(api._site(
                        1, f"lan-networks/{quote(str(nid), safe='')}"))
                    if detail is FAILED:
                        site_failed = True
                    elif isinstance(detail, dict):
                        network_details[str(nid)] = detail

            wlans = api.try_list(api._site(1, "wireless-network/wlans"),
                                 params={"page": 1, "pageSize": 50})
            if wlans is FAILED:
                site_failed = True
            # v2 is a grid of SSIDs; v1 returned groups (and is 400 on 6.3.2).
            ssids_result = api.try_get(
                api._site(2, "wireless-network/ssids"),
                params={"page": 1, "pageSize": 100})
            if ssids_result is FAILED or ssids_result is None:
                legacy = api.try_list(
                    api._site(1, "wireless-network/ssids"),
                    params={"page": 1, "pageSize": 100})
                if legacy is FAILED or (ssids_result is FAILED and legacy is None):
                    ssids_result = FAILED
                else:
                    ssids_result = legacy
            if ssids_result is FAILED:
                site_failed = True
            ssid_rows: list[dict] = []
            if isinstance(ssids_result, dict) and \
                    isinstance(ssids_result.get("data"), list):
                ssid_rows = [row for row in ssids_result["data"]
                             if isinstance(row, dict)]
            else:
                for item in _rows(ssids_result):
                    if not isinstance(item, dict):
                        continue
                    if isinstance(item.get("ssidList"), list):
                        ssid_rows.extend(row for row in item["ssidList"]
                                         if isinstance(row, dict))
                    else:
                        ssid_rows.append(item)
            ssid_ids: dict[str, str] = {}
            for ssid in ssid_rows:
                sid = ssid.get("ssidId") or ssid.get("id")
                if sid:
                    ssid_ids[str(sid)] = (ssid.get("ssidName")
                                          or ssid.get("name") or "")
            ssids: dict[str, Any] = {}
            for sid in sorted(ssid_ids):
                detail = api.try_get(api._site(
                    1, f"wireless-network/ssids/{quote(sid, safe='')}"))
                if detail is FAILED:
                    site_failed = True
                elif isinstance(detail, dict):
                    ssids[sid] = detail

            device_fetched: dict[str, dict[str, Any]] = {}
            for device in devices:
                mac = device.get("mac")
                if not mac:
                    continue
                dtype = device.get("type")
                entry: dict[str, Any] = {}
                entry["topology_clients"] = api.try_list(api._site(
                    2, f"topology/devices/{quote(str(mac), safe='')}/clients"))
                if dtype == "switch":
                    prefix = "switches/es" if device.get("subtype") == "es" else "switches"
                    entry["lldp"] = api.try_grid(api._site(
                        1, f"switches/{quote(str(mac), safe='')}/lldp-neighbors"),
                        page_size=200)
                    entry["topology"] = api.try_get(api._site(
                        2, f"devices/{quote(str(mac), safe='')}/device-link-topology"))
                    if device.get("subtype") == "es":
                        entry["network_overview"] = api.try_get(api._site(
                            1, f"switches/es/{quote(str(mac), safe='')}/network-overview"))
                    entry["general_config"] = api.try_get(api._site(
                        1, f"{prefix}/{quote(str(mac), safe='')}/general-config"))
                elif dtype == "ap":
                    entry["ports"] = api.try_get(api._site(
                        1, f"aps/{quote(str(mac), safe='')}/ports"))
                    entry["wired_uplink"] = api.try_get(api._site(
                        1, f"aps/{quote(str(mac), safe='')}/wired-uplink"))
                    entry["topology"] = api.try_get(api._site(
                        2, f"devices/{quote(str(mac), safe='')}/device-link-topology"))
                    entry["general_config"] = api.try_get(api._site(
                        1, f"aps/{quote(str(mac), safe='')}/general-config"))
                    entry["radio_config"] = api.try_get(api._site(
                        1, f"aps/{quote(str(mac), safe='')}/radio-config"))
                    entry["vlan_config"] = api.try_get(api._site(
                        1, f"aps/{quote(str(mac), safe='')}/vlan"))
                    entry["port_vlans"] = api.try_grid(api._site(
                        1, f"aps/{quote(str(mac), safe='')}/port-vlans"))
                device_fetched[str(mac)] = entry

        # ---- write phase: no network I/O from here on ----
        from ..normalize import canonical_name

        db.save_raw(conn, source=NAME, endpoint="devices/all", payload=devices)
        # not `clients` or `lan-networks`: their rows can hold a guest's voucher,
        # access, or PIN code, and the value of a DHCP option
        if isinstance(site_topology, (dict, list)):
            db.save_raw(conn, source=NAME, endpoint="topology", payload=site_topology)
        db.save_raw(conn, source=NAME, endpoint="lan-profiles", payload=profiles)
        if not devices:
            notes.append("devices: empty listing, kept the last good rows")

        prev_counters = _load_state(conn, COUNTER_STATE_KEY)
        seen_counters: dict[str, list] = {}
        prev_sampled = _load_state(conn, SAMPLED_STATE_KEY)
        seen_sampled: dict[str, float] = {}
        now_ts = db.now()

        url_host = urlparse(settings.omada_url).hostname
        prev_ctrl = _load_state(conn, CONTROLLER_STATE_KEY)
        stored_ctrl_name = prev_ctrl.get("name") if isinstance(prev_ctrl.get("name"), str) else None
        if controller:
            controller_name = str(controller.get("name") or stored_ctrl_name
                                  or url_host or "omada controller")
            ctrl_role = _controller_role(controller)
        else:
            controller_name = stored_ctrl_name or str(url_host or "omada controller")
            ctrl_role = prev_ctrl.get("role")
        ctrl_model = " ".join(p for p in (controller.get("model"), controller.get("category"))
                              if p) or controller.get("model")
        ctrl_os = (f"omada {controller.get('controllerVersion')}"
                   if controller.get("controllerVersion") else
                   (f"omada {controller.get('firmwareVersion')}"
                    if controller.get("firmwareVersion") else None))
        db.upsert_device(
            conn, name=controller_name, source=NAME, mgmt_ip=url_host,
            vendor="TP-Link", model=ctrl_model or None, os=ctrl_os,
            role=ctrl_role, status="up", serial=controller.get("sn"),
        )
        if ctrl_role is None:
            # a controller without a forwarding role (every model but the
            # ER7212PC) stays out of the topology; clear an earlier router row
            conn.execute(
                "UPDATE devices SET role = NULL WHERE name = ? AND source = ?",
                (controller_name, NAME))
        db.set_state(conn, CONTROLLER_STATE_KEY,
                     json.dumps({"name": controller_name, "role": ctrl_role}))

        # only the ports that LibreNMS has seen: a name that Omada wrote before
        # LibreNMS knew the device, or before a new label, must not hold on to
        # its port
        existing_by_device: dict[str, dict[str, str | None]] = {}
        for row in conn.execute(
                "SELECT d.name AS dev, i.name AS iface, i.mac AS mac "
                "FROM interfaces i JOIN devices d ON d.id = i.device_id "
                "WHERE i.librenms_seen IS NOT NULL"):
            existing_by_device.setdefault(canonical_name(row["dev"]), {})[
                row["iface"]] = row["mac"]

        mac_to_name: dict[str, str] = {}
        names_seen: set[str] = set()

        def seen_name(name: str) -> None:
            names_seen.update((name, canonical_name(name)))

        seen_name(controller_name)
        ports_by_switch: dict[str, list[dict]] = {}
        for port in switch_ports:
            key = _mac(port.get("switchMac"))
            if key:
                ports_by_switch.setdefault(key, []).append(port)
        device_by_mac = {_mac(d.get("mac")): d for d in devices if d.get("mac")}
        port_name_by_num: dict[tuple[str, int], str] = {}
        for sw_mac, ports in ports_by_switch.items():
            sw_dev = device_by_mac.get(sw_mac)
            sw_name = (_client_name(sw_dev) if sw_dev
                       else (ports[0].get("switchName") if ports else ""))
            existing = existing_by_device.get(canonical_name(sw_name), {}) if sw_name else {}
            for pnum, pname in _switch_port_names(ports, existing).items():
                port_name_by_num[(sw_mac, pnum)] = pname

        # networks: id -> (vlan id, name)
        network_vlan: dict[str, int] = {}
        seen_vids: set[int] = set()
        for network in networks:
            vid = network.get("vlan")
            if vid is None:
                continue
            try:
                vid_n = int(vid)
            except (TypeError, ValueError):
                continue
            if vid_n <= 0:
                continue
            seen_vids.add(vid_n)
            if network.get("id"):
                network_vlan[str(network["id"])] = vid_n
            conn.execute(
                "INSERT INTO vlans (vid, name, source, last_seen) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(vid) DO UPDATE SET last_seen=excluded.last_seen, "
                "name=COALESCE(vlans.name, excluded.name)",
                (vid_n, network.get("name") or None, NAME, db.now()))

        ap_by_mac: dict[str, dict] = {}
        sw_by_mac: dict[str, dict] = {}
        switch_names = {canonical_name(_client_name(d))
                        for d in devices if d.get("type") == "switch"}
        ap_names = {canonical_name(_client_name(d))
                    for d in devices if d.get("type") == "ap"}
        for device in devices:
            if device.get("mac"):
                mac_to_name[_mac(device["mac"])] = _client_name(device)
                if device.get("type") == "ap":
                    ap_by_mac[_mac(device["mac"])] = device
                elif device.get("type") == "switch":
                    sw_by_mac[_mac(device["mac"])] = device

        switch_port_speed: dict[tuple[str, int], int | None] = {}
        for port in switch_ports:
            ps = port.get("portStatus") or {}
            try:
                pnum = int(port.get("port"))
            except (TypeError, ValueError):
                continue
            if ps.get("linkStatus") == 1:
                switch_port_speed[(_mac(port.get("switchMac")), pnum)] =                     _speed_bps(ps.get("linkSpeed"))

        ap_ctx_by_mac: dict[str, dict[str, Any]] = {}
        ap_ctx_by_name: dict[str, dict[str, Any]] = {}
        for device in devices:
            if device.get("type") == "ap" and device.get("mac"):
                dmac = _mac(device["mac"])
                existing = existing_by_device.get(
                    canonical_name(_client_name(device)), {})
                fetched = device_fetched.get(str(device.get("mac"))) or {}
                ports_result = fetched.get("ports")
                labels = None
                if isinstance(ports_result, list):
                    labels = [str(p.get("lanPort") or p.get("name") or "")
                              for p in ports_result if isinstance(p, dict)]
                ctx = _ap_port_context(device, existing, labels)
                ap_ctx_by_mac[dmac] = ctx
                ap_ctx_by_name[canonical_name(_client_name(device))] = ctx

        # per-device topology clients: authoritative placement for hosts that
        # a device reports, while /clients supplies identity, IP and port labels
        topology_placements: dict[str, dict[str, Any]] = {}
        for device in devices:
            dtype = device.get("type")
            if dtype not in ("switch", "ap") or not device.get("mac"):
                continue
            fetched = device_fetched.get(str(device.get("mac")), {})
            rows = fetched.get("topology_clients")
            if not isinstance(rows, list):
                continue
            dev_mac = _mac(device.get("mac"))
            dev_name = _client_name(device)
            actx = ap_ctx_by_mac.get(dev_mac) if dtype == "ap" else None
            for row in rows:
                if not isinstance(row, dict):
                    continue
                cmac = _mac(row.get("mac"))
                if not cmac:
                    continue
                wireless = bool(row.get("wireless"))
                interface = None
                if dtype == "switch":
                    info = row.get("upSwitchInfo")
                    port = ((info or {}).get("port") or {}).get("port") \
                        if isinstance(info, dict) else None
                    try:
                        pnum = int(port)
                    except (TypeError, ValueError):
                        pnum = None
                    if pnum is not None:
                        interface = port_name_by_num.get((dev_mac, pnum),
                                                         f"Port{pnum}")
                elif wireless:
                    ap_info = row.get("upApInfo")
                    if isinstance(ap_info, dict):
                        interface = ap_info.get("ssid") or None
                topology_placements[cmac] = {
                    "device": dev_name, "interface": interface,
                    "device_mac": dev_mac, "device_type": dtype,
                    "wireless": wireless, "ap_ctx": actx,
                }

        port_vlan_rows: list[tuple[str, str, int, int]] = []
        device_vlan_rows: list[tuple[str, int]] = []
        failed_port_vlans: set[str] = set()
        failed_config_devices: set[str] = set()
        topology_errors: dict[tuple[str, int], dict] = {}
        topology_pending: list[tuple[str, str, str, str, Any]] = []
        pending_links: list[tuple[str, str, str, str, str]] = []
        config_docs: list[tuple[str, dict, str]] = []

        n_ports = n_aps = n_switches = 0
        for device in devices:
            dtype = device.get("type")
            if dtype in ("gateway", "router"):
                # gateways are skipped entirely until they have a model of
                # their own: no device row, no interfaces, no empty box on
                # the Routed map
                continue
            if dtype not in ("ap", "switch"):
                continue
            dev_mac = _mac(device.get("mac"))
            dev_name = _client_name(device)
            seen_name(dev_name)
            role = DEVICE_ROLES.get(dtype)
            status = DEVICE_STATUS.get(device.get("status"), "unknown")
            live = status == "up"
            model = (device.get("showModel") or device.get("model")
                     or device.get("modelName"))
            firmware = device.get("firmwareVersion")
            os_text = f"omada {firmware}" if firmware else None
            dev_id = db.upsert_device(
                conn, name=dev_name, source=NAME, mgmt_ip=device.get("ip"),
                vendor="TP-Link", model=model, os=os_text, role=role,
                status=status, serial=device.get("sn"),
            )
            uptime = _uptime_s(device.get("uptime"))
            if live and uptime is not None:
                db.record_boot(conn, dev_name, NAME, ref=_mac(device.get("mac")),
                               uptime_s=uptime)
            fetched = device_fetched.get(str(device.get("mac")), {})

            if dtype == "switch":
                n_switches += 1
                sw_existing = existing_by_device.get(canonical_name(dev_name), {})
                sw_fold = {name.casefold(): name for name in sw_existing}
                # topology successor wiredUpInfo carries per-port error/drop counters
                topo = fetched.get("topology")
                if isinstance(topo, dict):
                    topo = [topo]
                if isinstance(topo, list):
                    for node in topo:
                        if not isinstance(node, dict):
                            continue
                        for succ in node.get("successors") or []:
                            if not isinstance(succ, dict):
                                continue
                            info = succ.get("wiredUpInfo") or {}
                            up = (info.get("upLinkPort") or {}).get("port")
                            try:
                                pnum = int(up)
                            except (TypeError, ValueError):
                                continue
                            topology_errors[(dev_mac, pnum)] = info
                            smac = _mac(succ.get("mac"))
                            remote = mac_to_name.get(smac) or succ.get("name")
                            if succ.get("type") in ("switch", "gateway") and remote \
                                    and remote != dev_name:
                                local_port = port_name_by_num.get((dev_mac, pnum),
                                                                  f"Port{pnum}")
                                rport = (info.get("port") or {}).get("port") or "?"
                                topology_pending.append((dev_name, local_port,
                                                         str(remote), smac, rport))
                sw_ports = ports_by_switch.get(dev_mac, [])
                sw_names = _switch_port_names(sw_ports, sw_existing)
                for pnum_i, pname in sw_names.items():
                    port_name_by_num[(dev_mac, pnum_i)] = pname
                written: set[str] = set()
                for port in sorted(sw_ports,
                                   key=lambda p: p.get("port") or 0):
                    pnum = port.get("port")
                    try:
                        pnum_i = int(pnum)
                    except (TypeError, ValueError):
                        pnum_i = None
                    label = _port_name(port)
                    pname = sw_names.get(pnum_i) if pnum_i is not None else None
                    pname = pname or sw_fold.get(label.casefold(), label)
                    description = (label if label
                                   and label.casefold() != pname.casefold()
                                   else None)
                    ps = port.get("portStatus") or {}
                    oper = admin = speed = None
                    if live:
                        oper = "up" if ps.get("linkStatus") == 1 else "down"
                        admin = "down" if port.get("disable") else "up"
                        speed = (_speed_bps(ps.get("linkSpeed"))
                                 if oper == "up" else None)
                    in_bps = out_bps = None
                    in_err = out_err = in_drop = out_drop = None
                    sample_live = live and oper == "up"
                    key = json.dumps(["sw", dev_name, pname])
                    if sample_live and _due(prev_sampled, now_ts, key, seen_sampled):
                        err = topology_errors.get((dev_mac, pnum_i), {})
                        cur = [
                            ps.get("rx"), ps.get("tx"),
                            err.get("rxErrPkts"), err.get("txErrPkts"),
                            err.get("rxDropPkts"), err.get("txDropPkts"),
                        ]
                        (in_bps, out_bps, in_err, out_err,
                         in_drop, out_drop) = _deltas(
                            prev_counters, now_ts, key, cur, seen_counters)
                    elif sample_live and key in prev_counters:
                        seen_counters[key] = prev_counters[key]
                    db.upsert_interface(
                        conn, device_id=dev_id, name=pname, source=NAME,
                        reports_rates=True, oper_status=oper, admin_status=admin,
                        speed_bps=speed, in_bps=in_bps, out_bps=out_bps,
                        description=description,
                    )
                    db.record_rates(
                        conn, dev_name, pname, in_bps=in_bps, out_bps=out_bps,
                        in_errors=in_err, out_errors=out_err,
                        in_discards=in_drop, out_discards=out_drop,
                        speed_bps=speed,
                    )
                    n_ports += 1
                    written.add(pname)
                if written:
                    _retire_ports(conn, dev_name, written)

                # VLAN membership: ES network-overview is authoritative; only
                # an unsupported path (None) falls back to the port profile.
                overview = fetched.get("network_overview")
                if not sw_ports or not live:
                    # listed without its ports, or offline: what the controller
                    # says of it now is no change of its config or its VLANs
                    overview = FAILED
                overview_failed = overview is FAILED
                overview_unsupported = overview is None
                overview_rows = _rows(overview)
                if overview_failed:
                    failed_port_vlans.update((dev_name, canonical_name(dev_name)))
                    failed_config_devices.add(canonical_name(dev_name))
                if overview_rows:
                    for row in overview_rows:
                        if not isinstance(row, dict):
                            continue
                        try:
                            vid = int(row.get("vlan"))
                        except (TypeError, ValueError):
                            continue
                        if vid <= 0:
                            continue
                        seen_vids.add(vid)
                        ports_seen = False
                        for field, tagged in (("nativePorts", 0),
                                              ("untaggedPorts", 0),
                                              ("taggedPorts", 1)):
                            for pnum in row.get(field) or []:
                                try:
                                    pnum_i = int(pnum)
                                except (TypeError, ValueError):
                                    continue
                                pname = port_name_by_num.get((dev_mac, pnum_i),
                                                             f"Port{pnum_i}")
                                port_vlan_rows.append((dev_name, pname, vid, tagged))
                                ports_seen = True
                        if ports_seen:
                            device_vlan_rows.append((dev_name, vid))
                        conn.execute(
                            "INSERT INTO vlans (vid, name, source, last_seen) "
                            "VALUES (?, ?, ?, ?) ON CONFLICT(vid) DO UPDATE SET "
                            "last_seen=excluded.last_seen, "
                            "name=COALESCE(vlans.name, excluded.name)",
                            (vid, row.get("name") or None, NAME, db.now()))
                elif overview_unsupported:
                    # generic switches (and APs are separate): derive from the
                    # port profile, using the ES tagged list for ES switches
                    profile_by_id = {str(p.get("id")): p for p in profiles if p.get("id")}
                    for port in ports_by_switch.get(dev_mac, []):
                        try:
                            pnum_i = int(port.get("port"))
                        except (TypeError, ValueError):
                            pnum_i = None
                        pname = port_name_by_num.get((dev_mac, pnum_i),
                                                     _port_name(port))
                        prof = profile_by_id.get(str(port.get("profileId")), {})
                        native_id = port.get("nativeNetworkId") or prof.get("nativeNetworkId")
                        native_vid = network_vlan.get(str(native_id))
                        if native_vid:
                            port_vlan_rows.append((dev_name, pname, native_vid, 0))
                            device_vlan_rows.append((dev_name, native_vid))
                            seen_vids.add(native_vid)
                        for field in ("untagNetworkIds",):
                            for nid in prof.get(field) or []:
                                vid = network_vlan.get(str(nid))
                                if vid:
                                    port_vlan_rows.append((dev_name, pname, vid, 0))
                                    device_vlan_rows.append((dev_name, vid))
                                    seen_vids.add(vid)
                        tag_field = ("esEnableTaggedNetworkIds"
                                     if device.get("subtype") == "es"
                                     else "tagNetworkIds")
                        for nid in prof.get(tag_field) or []:
                            vid = network_vlan.get(str(nid))
                            if vid:
                                port_vlan_rows.append((dev_name, pname, vid, 1))
                                device_vlan_rows.append((dev_name, vid))
                                seen_vids.add(vid)

                # LLDP neighbors, which the controller relays
                for neighbor in _rows(fetched.get("lldp")):
                    if not isinstance(neighbor, dict):
                        continue
                    try:
                        pnum_i = int(neighbor.get("portId"))
                    except (TypeError, ValueError):
                        continue
                    local_port = port_name_by_num.get((dev_mac, pnum_i), f"Port{pnum_i}")
                    remote_mac = _mac(neighbor.get("deviceId"))
                    remote_name = mac_to_name.get(remote_mac) or neighbor.get("systemName")
                    if not remote_name or remote_name == dev_name:
                        continue
                    remote_port = neighbor.get("neighborPortId")
                    remote_ctx = ap_ctx_by_mac.get(remote_mac)
                    if remote_ctx is not None:
                        mapped = _ap_resolve_port(remote_ctx, remote_port)
                        remote_port = mapped if mapped is not None else "?"
                    elif remote_mac in sw_by_mac or remote_mac in ports_by_switch:
                        remote_port = _switch_far_port(
                            remote_mac, remote_port, port_name_by_num)
                    elif not isinstance(remote_port, str) or not remote_port \
                            or _MACISH.fullmatch(remote_port):
                        remote_port = "?"
                    pending_links.append((dev_name, local_port, str(remote_name),
                                          remote_port, NAME))

                canon = canonical_name(dev_name)
                if any(fetched.get(k) is FAILED
                       for k in ("general_config", "network_overview")):
                    failed_config_devices.add(canon)
                config_docs.append((canon, {
                    "source": NAME, "kind": "switch", "device": canon,
                    "mac": device.get("mac"), "model": model, "firmware": firmware,
                    "general_config": _filter_config(
                        fetched.get("general_config"), _GENERAL_CONFIG_FIELDS),
                    "ports": [_port_config(p) for p in sorted(
                        ports_by_switch.get(dev_mac, []),
                        key=lambda p: p.get("port") or 0)],
                    "network_overview": _overview_config(overview),
                }, "omada api snapshot (switch)"))
                continue

            # ---- AP ----
            n_aps += 1
            ap_existing = existing_by_device.get(canonical_name(dev_name), {})
            ap_ctx = ap_ctx_by_mac.get(dev_mac) or _ap_port_context(device, ap_existing)
            uplink_result = fetched.get("wired_uplink")
            uplink = (uplink_result or {}).get("wiredUplink") \
                if isinstance(uplink_result, dict) else {}
            if not isinstance(uplink, dict):
                uplink = {}
            # the SNMP name for the physical uplink (see the module docstring); Omada's
            # wired-uplink port label is unreliable and never names an interface
            up_iface = ap_ctx["uplink"]
            up_existing = up_iface in ap_existing
            ap_mac = _mac(device.get("mac"))
            in_bps = out_bps = None
            in_err = out_err = in_drop = out_drop = None
            oper = admin = speed = None
            if uplink:
                if live:
                    oper = "up" if uplink.get("linkStatus") == 1 else "down"
                    admin = oper
                    speed = (_speed_bps(uplink.get("linkSpeed"))
                             if oper == "up" else None)
                    # Ethernet link speed is negotiated at both ends; when
                    # the AP's wired-uplink cache disagrees with the linked
                    # switch port, the switch port is authoritative.
                    if oper == "up":
                        link_mac = _mac(uplink.get("uplinkMac"))
                        try:
                            link_port = int(uplink.get("uplinkPort"))
                        except (TypeError, ValueError):
                            link_port = None
                        if link_mac in sw_by_mac and link_port is not None:
                            switch_speed = switch_port_speed.get(
                                (link_mac, link_port))
                            if switch_speed:
                                speed = switch_speed
                sample_live = live and oper == "up"
                key = json.dumps(["ap", dev_name, up_iface])
                if sample_live and _due(prev_sampled, now_ts, key, seen_sampled):
                    cur = [
                        uplink.get("downBytes"), uplink.get("upBytes"),
                        uplink.get("downErrorsPackets"), uplink.get("upErrorsPackets"),
                        uplink.get("downDropPackets"), uplink.get("upDropPackets"),
                    ]
                    (in_bps, out_bps, in_err, out_err,
                     in_drop, out_drop) = _deltas(
                        prev_counters, now_ts, key, cur, seen_counters)
                elif sample_live and key in prev_counters:
                    seen_counters[key] = prev_counters[key]
                db.upsert_interface(
                    conn, device_id=dev_id, name=up_iface, source=NAME,
                    reports_rates=True, oper_status=oper, admin_status=admin,
                    speed_bps=speed, in_bps=in_bps, out_bps=out_bps,
                    mac=ap_mac, description=None if up_existing else "uplink",
                )
                db.record_rates(
                    conn, dev_name, up_iface, in_bps=in_bps, out_bps=out_bps,
                    in_errors=in_err, out_errors=out_err,
                    in_discards=in_drop, out_discards=out_drop, speed_bps=speed,
                )
                switch_mac = _mac(uplink.get("uplinkMac"))
                switch_name = mac_to_name.get(switch_mac) or uplink.get("name")
                remote = uplink.get("uplinkPort")
                remote_port = remote
                if remote is not None:
                    try:
                        remote_port = port_name_by_num.get(
                            (switch_mac, int(remote)), f"Port{int(remote)}")
                    except (TypeError, ValueError):
                        remote_port = str(remote)
                if switch_name:
                    remote_ctx = ap_ctx_by_mac.get(switch_mac)
                    if remote_ctx is not None:
                        remote_port = _ap_resolve_port(remote_ctx, remote)
                        if remote_port is None:
                            remote_port = "?"
                    elif remote is not None:
                        try:
                            remote_port = port_name_by_num.get(
                                (switch_mac, int(remote)), f"Port{int(remote)}")
                        except (TypeError, ValueError):
                            remote_port = str(remote)
                if switch_name and remote_port:
                    pending_links.append((dev_name, up_iface, str(switch_name),
                                          str(remote_port), NAME))
            else:
                # no wired uplink reported: still keep the AP's identity port
                db.upsert_interface(conn, device_id=dev_id, name=up_iface,
                                    source=NAME, mac=ap_mac,
                                    description=None if up_existing else "uplink")

            # AP ports: the controller's port list names every downlink (the
            # uplink ETH0 is not in it; wired-uplink above is). A successful
            # read is authoritative for the port set and carries status/speed;
            # an unsupported one keeps the evidence logic and seeds a known
            # model's ports identity only; a failed one changes nothing.
            ap_downlink_ports: set[str] = set()
            ports_result = fetched.get("ports")
            if isinstance(ports_result, list):
                for port in ports_result:
                    if not isinstance(port, dict):
                        continue
                    label = port.get("lanPort") or port.get("name")
                    if not label and port.get("port") is not None:
                        label = f"ETH{port.get('port')}"
                    mapped = _ap_resolve_port(ap_ctx, label)
                    if not mapped or mapped == up_iface:
                        continue
                    ap_downlink_ports.add(mapped)
                    attrs: dict[str, Any] = {}
                    if live:
                        enabled = port.get("status")
                        if isinstance(enabled, bool):
                            attrs["admin_status"] = "up" if enabled else "down"
                        link = port.get("linkStatus")
                        if link in (0, 1):
                            attrs["oper_status"] = "up" if link == 1 else "down"
                            if link == 1:
                                speed = _speed_bps(port.get("linkSpeed"))
                                if speed:
                                    attrs["speed_bps"] = speed
                    if mapped in ap_existing:
                        if attrs:
                            db.upsert_interface(conn, device_id=dev_id,
                                                name=mapped, source=NAME, **attrs)
                    else:
                        db.upsert_interface(conn, device_id=dev_id, name=mapped,
                                            source=NAME,
                                            description="wired downlink", **attrs)
            elif ports_result is None:
                # unsupported: evidence from clients and port VLANs
                for row in _rows(fetched.get("port_vlans")):
                    if not isinstance(row, dict):
                        continue
                    for field in ("nativePorts", "untagPorts", "tagPorts"):
                        for pname in row.get(field) or []:
                            if isinstance(pname, str) and pname:
                                mapped = _ap_resolve_port(ap_ctx, pname)
                                if mapped:
                                    ap_downlink_ports.add(mapped)
                for client in clients:
                    if (client.get("connectDevType") == "ap"
                            and _mac(client.get("apMac")) == dev_mac
                            and client.get("portName")):
                        mapped = _ap_resolve_port(ap_ctx, client["portName"])
                        if mapped:
                            ap_downlink_ports.add(mapped)
                for pname in sorted((ap_downlink_ports | ap_ctx.get("seed", set()))
                                    - {up_iface}):
                    if pname not in ap_existing:
                        db.upsert_interface(conn, device_id=dev_id, name=pname,
                                            source=NAME, description="wired downlink")
            # A downlink can be known only from a client on it, so a port of this
            # model stays when the client leaves. On a successful port list,
            # the list is what stays; a downlink it no longer holds retires.
            if live and (isinstance(ports_result, list) or (
                    ports_result is None
                    and FAILED not in (uplink_result, fetched.get("port_vlans")))):
                stored = {r[0] for r in conn.execute(
                    "SELECT i.name FROM interfaces i JOIN devices d ON d.id = i.device_id "
                    "WHERE d.name IN (?, ?)", (dev_name, canonical_name(dev_name)))}
                keep = {up_iface} | ap_downlink_ports
                if ports_result is None:
                    keep |= set(ap_ctx["port_map"].values()) & stored
                _retire_ports(conn, dev_name, keep)

            # AP port_vlans rows (localVlanId -> native/untag/tag ports)
            port_vlans = fetched.get("port_vlans")
            if not live:
                port_vlans = FAILED     # offline: what it says now is no change
            if not isinstance(port_vlans, list):
                failed_port_vlans.update((dev_name, canonical_name(dev_name)))
                if port_vlans is FAILED:
                    failed_config_devices.add(canonical_name(dev_name))
            for row in _rows(port_vlans):
                if not isinstance(row, dict):
                    continue
                try:
                    vid = int(row.get("localVlanId"))
                except (TypeError, ValueError):
                    continue
                if vid <= 0:
                    continue
                seen_vids.add(vid)
                had_port = False
                for field, tagged in (("nativePorts", 0), ("untagPorts", 0),
                                      ("tagPorts", 1)):
                    for pname in row.get(field) or []:
                        if not isinstance(pname, str) or not pname:
                            continue
                        mapped = _ap_resolve_port(ap_ctx, pname)
                        if not mapped:
                            continue
                        port_vlan_rows.append((dev_name, mapped, vid, tagged))
                        had_port = True
                if had_port:
                    device_vlan_rows.append((dev_name, vid))

            canon = canonical_name(dev_name)
            if any(fetched.get(k) is FAILED for k in (
                    "general_config", "radio_config", "vlan_config", "port_vlans",
                    "ports")):
                failed_config_devices.add(canon)
            config_docs.append((canon, {
                "source": NAME, "kind": "ap", "device": canon,
                "mac": device.get("mac"), "model": model, "firmware": firmware,
                "general_config": _filter_config(
                    fetched.get("general_config"), _GENERAL_CONFIG_FIELDS),
                "radio_config": _radio_config(fetched.get("radio_config")),
                "vlan_config": _vlan_config(fetched.get("vlan_config")),
                "port_vlans": _port_vlans_config(fetched.get("port_vlans")),
            }, "omada api snapshot (ap)"))

        # site topology: materialize opaque STP bridge nodes as unmanaged
        # switches, and link known devices
        topology_edge_links: list[tuple[str, str, str, str]] = []
        if not isinstance(site_topology, dict) \
                or not isinstance(site_topology.get("topologyNodes"), list):
            # not read, which doesn't say that a bridge is gone
            for (bridge_name,) in conn.execute(
                    "SELECT name FROM devices WHERE source = ? "
                    "AND role = 'unmanaged-switch'", (NAME,)).fetchall():
                seen_name(bridge_name)
        else:
            topology_nodes = [n for n in site_topology["topologyNodes"]
                              if isinstance(n, dict)]
            for node in topology_nodes:
                nmac = _mac(node.get("mac") or node.get("name"))
                raw = str(node.get("mac") or node.get("name") or "").lower()
                if node.get("type") == "other" and _STP_BRIDGE_ID.fullmatch(raw):
                    bridge_name = nmac
                    db.upsert_device(
                        conn, name=bridge_name, source=NAME,
                        role="unmanaged-switch", status="up",
                        model="omada STP bridge")
                    seen_name(bridge_name)
                    mac_to_name[nmac] = bridge_name
            node_by_mac = {_mac(n.get("mac") or n.get("name")): n
                           for n in topology_nodes}
            for edge in _rows(site_topology.get("topologyEdges")):
                if not isinstance(edge, dict):
                    continue
                up_mac = _mac(edge.get("upLinkMac"))
                down_mac = _mac(edge.get("downLinkMac"))
                up_name = mac_to_name.get(up_mac)
                down_name = mac_to_name.get(down_mac)
                if not up_name or not down_name or up_name == down_name:
                    continue
                up_node = node_by_mac.get(up_mac) or {}
                down_node = node_by_mac.get(down_mac) or {}

                def end_interface(dev_mac: str, node: dict,
                                  other_node: dict, edge_port: Any,
                                  *, upstream_side: bool) -> str:
                    if _STP_BRIDGE_ID.fullmatch(dev_mac.lower()):
                        return "?"
                    if isinstance(edge_port, dict):
                        edge_port = edge_port.get("port") or edge_port.get("name")
                    if edge_port in (None, "") and upstream_side:
                        wired = (other_node.get("wiredUpLink")
                                 if isinstance(other_node, dict) else None)
                        up_port = (wired.get("upLinkPort")
                                   if isinstance(wired, dict) else None)
                        if isinstance(up_port, dict):
                            edge_port = up_port.get("port")
                    dev = device_by_mac.get(dev_mac)
                    dtype = (dev or {}).get("type") or node.get("type")
                    if dtype == "switch" and edge_port not in (None, ""):
                        try:
                            pnum = int(edge_port)
                        except (TypeError, ValueError):
                            return str(edge_port)
                        return port_name_by_num.get((dev_mac, pnum),
                                                    f"Port{pnum}")
                    if dtype == "ap":
                        actx = ap_ctx_by_mac.get(dev_mac)
                        if actx is not None:
                            return actx["uplink"]
                        label = (str(edge_port)
                                 if edge_port not in (None, "") else None)
                        if label:
                            mapped = _ap_resolve_port(
                                _ap_port_context(dev or {}, {}), label)
                            if mapped:
                                return mapped
                    return "?"

                up_if = end_interface(up_mac, up_node, down_node,
                                      edge.get("upLinkPort"), upstream_side=True)
                down_if = end_interface(down_mac, down_node, up_node,
                                        edge.get("port"), upstream_side=False)
                topology_edge_links.append((up_name, up_if, down_name, down_if))

        # retire devices the controller forgot, scoped and guarded
        if devices and names_seen:
            names_json = json.dumps(sorted(names_seen))
            gone = [r[0] for r in conn.execute(
                "SELECT name FROM devices WHERE source = ? AND name NOT IN "
                "(SELECT value FROM json_each(?))", (NAME, names_json))]
            conn.execute(
                "DELETE FROM devices WHERE source = ? AND name NOT IN "
                "(SELECT value FROM json_each(?))", (NAME, names_json))
            if gone:
                from ..normalize import forget_links
                forget_links(conn, gone)

        # links (devices exist and pruned first). A switch that had ports and is
        # listed without them now has no names for them: `Port1` would be a
        # second cable beside the stored one
        unlisted = {name for mac, d in sw_by_mac.items() if mac not in ports_by_switch
                    for name in (_client_name(d), canonical_name(_client_name(d)))}
        unlisted = {r[0] for r in conn.execute(
            "SELECT DISTINCT d.name FROM devices d JOIN interfaces i ON i.device_id = d.id "
            "WHERE i.others_seen IS NOT NULL "
            "AND d.name IN (SELECT value FROM json_each(?))", (json.dumps(sorted(unlisted)),))}
        unlisted = {canonical_name(name) for name in unlisted}

        def named(link: tuple) -> bool:
            return not unlisted & {canonical_name(link[0]), canonical_name(link[2])}

        pending_links = list(filter(named, pending_links))
        topology_pending = list(filter(named, topology_pending))
        topology_edge_links = list(filter(named, topology_edge_links))
        for a_dev, a_if, b_dev, b_if, source in pending_links:
            if a_dev == b_dev:
                continue
            db.upsert_link(conn, a_device=a_dev, a_interface=a_if,
                           b_device=b_dev, b_interface=b_if, source=source)
        for a_dev, a_if, b_dev, b_mac, b_port in topology_pending:
            b_if = _switch_far_port(b_mac, b_port, port_name_by_num)
            db.upsert_link(conn, a_device=a_dev, a_interface=a_if,
                           b_device=b_dev, b_interface=b_if, source=NAME)
        # site topology edges: add links for pairs the other reads didn't
        # already connect (notably the APs around a materialized STP bridge)
        known_pairs = {frozenset((r["a_device"], r["b_device"]))
                       for r in conn.execute(
                           "SELECT a_device, b_device FROM links "
                           "WHERE source NOT IN ('fdb-inference', 'fdb-uplink', ?)", (NAME,))}
        known_pairs.update(frozenset((a, b)) for a, _, b, _, _ in pending_links)
        known_pairs.update(frozenset((a, b)) for a, _, b, _, _ in topology_pending)
        for a_dev, a_if, b_dev, b_if in topology_edge_links:
            pair = frozenset((a_dev, b_dev))
            has_bridge = (_STP_BRIDGE_ID.fullmatch(a_dev) is not None
                          or _STP_BRIDGE_ID.fullmatch(b_dev) is not None)
            if pair in known_pairs and not has_bridge:
                continue
            db.upsert_link(conn, a_device=a_dev, a_interface=a_if,
                           b_device=b_dev, b_interface=b_if, source=NAME)
            known_pairs.add(pair)

        # VLANs: refresh only when the listings came back
        if devices and (networks or port_vlan_rows or device_vlan_rows
                        or failed_port_vlans):
            # dedupe device rows; one row per (device, vid)
            _set_vlan_rows(conn, seen_vids, port_vlan_rows,
                           sorted(set(device_vlan_rows)), failed_port_vlans)

        # clients -> endpoints, sightings, fdb
        fdb_rows: list[tuple[str, str, str, int]] = []
        sightings: list[tuple] = []
        on_ap_macs: list[str] = []
        n_clients = 0
        for client in clients:
            mac = _mac(client.get("mac"))
            if not mac:
                continue
            ap_name = mac_to_name.get(_mac(client.get("apMac"))) or client.get("apName")
            sw_name = mac_to_name.get(_mac(client.get("switchMac"))) or client.get("switchName")
            vlan = client.get("vid")
            try:
                vlan_i = int(vlan) if vlan not in (None, "") else None
            except (TypeError, ValueError):
                vlan_i = None
            if vlan_i == 0:
                vlan_i = None
            device_attached = None
            interface_attached = None
            if client.get("wireless"):
                device_attached = ap_name
                interface_attached = client.get("ssid") or None
            else:
                if client.get("connectDevType") == "switch" or sw_name:
                    device_attached = sw_name
                    port = client.get("port")
                    interface_attached = None
                    if sw_name:
                        smac = _mac(client.get("switchMac"))
                        try:
                            interface_attached = port_name_by_num.get((smac, int(port)))
                        except (TypeError, ValueError):
                            interface_attached = None
                    interface_attached = (interface_attached or client.get("portName")
                                          or client.get("standardPort")
                                          or (f"Port{port}" if port is not None else None))
                elif client.get("connectDevType") == "ap" or ap_name:
                    device_attached = ap_name
                    actx = ap_ctx_by_mac.get(_mac(client.get("apMac")))
                    if actx is None and ap_name:
                        actx = ap_ctx_by_name.get(canonical_name(str(ap_name)))
                    label = client.get("portName") or (
                        f"ETH{client.get('port')}"
                        if client.get("port") is not None else None)
                    if actx is not None:
                        interface_attached = (_ap_resolve_port(actx, label)
                                              or actx["uplink"])
                    else:
                        interface_attached = label
            # per-device topology is authoritative for the device/SSID;
            # /clients fills identity, IP and wired-AP port labels
            topo = topology_placements.get(mac)
            if topo:
                if topo.get("device"):
                    device_attached = topo["device"]
                if topo.get("interface"):
                    interface_attached = topo["interface"]
                elif (not topo.get("wireless")
                      and topo.get("device_type") == "ap"):
                    actx = topo.get("ap_ctx")
                    label = client.get("portName") or (
                        f"ETH{client.get('port')}"
                        if client.get("port") is not None else None)
                    if actx is not None and label:
                        interface_attached = (_ap_resolve_port(actx, label)
                                              or actx["uplink"])
            wired_switch = (not client.get("wireless")
                            and device_attached is not None
                            and canonical_name(str(device_attached))
                            in switch_names)
            if wired_switch:
                # wired switch hosts are placed by normalize from fdb; the
                # controller's direct claim is not written as a fixed place
                db.upsert_endpoint(
                    conn, mac=mac, source=NAME, ip=client.get("ip") or None,
                    hostname=client.get("name") or client.get("hostName") or None,
                    vlan=vlan_i,
                )
            else:
                db.upsert_endpoint(
                    conn, mac=mac, source=NAME, ip=client.get("ip") or None,
                    hostname=client.get("name") or client.get("hostName") or None,
                    device=device_attached, interface=interface_attached,
                    vlan=vlan_i,
                )
            n_clients += 1
            if (device_attached is not None
                    and canonical_name(str(device_attached)) in ap_names):
                on_ap_macs.append(mac)
            sightings.append((mac, client.get("ip"), client.get("hostName")))
            if not client.get("wireless") and device_attached and interface_attached:
                fdb_rows.append((device_attached, interface_attached, mac,
                                 vlan_i or 0))
        if clients:
            db.save_sightings(conn, source=NAME, kind="client", rows=sightings)
            db.retire_clients(conn, source=NAME, keep=on_ap_macs)
            conn.execute("DELETE FROM fdb WHERE source = ?", (NAME,))
            conn.executemany(
                "INSERT OR IGNORE INTO fdb "
                "(device, interface, mac, source, vlan) VALUES (?, ?, ?, ?, ?)",
                [(dev, iface, mac, NAME, vid)
                 for dev, iface, mac, vid in fdb_rows],
            )
        else:
            if sightings or not clients:
                db.save_sightings(conn, source=NAME, kind="client", rows=sightings)
            notes.append("clients: empty listing, kept the last good rows")

        db.set_state(conn, COUNTER_STATE_KEY, json.dumps(seen_counters))
        db.set_state(conn, SAMPLED_STATE_KEY, json.dumps(seen_sampled))

        # config history: site-wide intent under the controller, per device
        controller_cfg = {k: controller.get(k) for k in (
            "name", "macAddress", "timeZone", "controllerVersion", "category",
            "model", "firmwareVersion", "sn", "controllerType") if k in controller}
        site_doc = {
            "source": NAME, "kind": "site", "site": site_name,
            "controller": controller_cfg or None,
            "lan_networks": _lan_network_rows(networks),
            "lan_network_details": _lan_network_rows(
                [network_details[k] for k in sorted(network_details)]),
            "lan_profiles": _config_rows(profiles, _LAN_PROFILE_FIELDS,
                                         _LAN_PROFILE_NESTED),
            "wlans": _config_rows(wlans, _WLAN_FIELDS, key="wlanId")
            if wlans else None,
            "ssids": [cfg for k in sorted(ssids)
                      if (cfg := _ssid_config(ssids[k])) is not None] or None,
        }
        new_revs = 0
        controller_canon = canonical_name(controller_name)
        if not site_failed and _save_config(
                conn, settings, controller_canon, site_doc,
                "omada api snapshot (site)"):
            new_revs += 1
        for dev_key, document, message in config_docs:
            if dev_key in failed_config_devices:
                continue
            if _save_config(conn, settings, dev_key, document, message):
                new_revs += 1

        parts = [f"{n_switches} switches, {n_aps} APs"]
        parts.append(f"{n_ports} ports, {n_clients} clients, {len(fdb_rows)} fdb")
        if new_revs:
            parts.append(f"{new_revs} new config revision{'s' if new_revs != 1 else ''}")
        if failed_config_devices:
            n = len(failed_config_devices)
            notes.append(f"kept the last config of {n} device{'s' if n != 1 else ''}")
        if notes:
            parts.append("; ".join(notes))
        return ", ".join(parts)


register(OmadaCollector())
