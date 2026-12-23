"""Break-glass snapshot generator (phase 5).

One fully self-contained HTML file: the interactive topology map (d3 inlined),
every device with its ports, links, VLANs, subnets, endpoints (ARP/leases),
gateways, 24h traffic graphs for linked ports (data URIs), and the latest
device configs — redacted. Zero external requests; openable from a laptop
with no connectivity. A snapshot ends up on cloud-synced storage: configs are
scrubbed on the way in, and the whole file is still treated as leakable.
"""

from __future__ import annotations

import base64
import contextlib
import json
import logging
import os
import re
import shutil
import tempfile
import time
from pathlib import Path

import httpx

from . import addresses, db, device_view, link_sources, spare_ports
from . import routed
from .attention import current_gateways, gateway_totals
from .config import Settings
from .redact import SECRET_KEY_RE, redact_xml, stamp, strip_stamps
from .retention import alert_prunable, classify, year_of
from .timefmt import local_time
from .ports import natural, port_kind

log = logging.getLogger(__name__)

# a line whose remainder follows one of these introduces a secret — keep the
# context up to the keyword, redact the rest. Overzealous by design: this
# file lands on cloud storage, so err toward redacting too much.
SECRET_PAT = re.compile(
    # keyword suffixes stop at '=': in a `wpa2-pre-shared-key=...` pair the
    # value is the secret, and \S* swallowed it as part of the keyword
    r"(password|passwd|secret|community|pre-?shared-key|psk\b|wpa[\w-]*|"
    r"passphrase|tcp-md5-key|"
    r"auth(?:entication)?(?:-| )?(?:key|password|md5|sha|text)|"
    # HSRP/VRRP: `standby 1 authentication SECRET`, no keyword before it
    r"(?:standby|vrrp)(?: \d+)? authentication|"
    r"priv(?:acy)?(?:-| )?(?:key|password|protocol)|"
    r"encrypted|private-key|otp[\w-]*|totp[\w-]*|\bseed\b|"
    r"key-string|message-digest-key|(?:isakmp|tunnel) key\b|"
    # a bare `key 7 ...` inside an IOS-XE `tacacs server`/`radius server`
    # block, and the per-group `server-private ADDR ... key ...`
    r"^\s+key(?=\s)|server-private \S+|"
    # OpenWrt UCI: `option key '...'`, WEP key1-4, WireGuard private_key and
    # preshared_key, any psk option; Aruba `mgmt-user NAME [ROLE] PASSWORD`
    r"\boption \w*(?:key|psk)\w*|mgmt-user \S+|"
    # the community string of `snmp-server host` follows the address and
    # an optional notification type and version, with no keyword before it
    r"snmp-server host \S+(?: (?:traps|informs))?(?: version (?:1|2c|3 \S+))?|"
    r"snmp-server user \S+|tacacs|radius[- ]server|"
    # SNMP elsewhere: Comware `params securityname <community>` and
    # `usm-user ... authentication-mode sha <key> privacy-mode ...`,
    # net-snmp `createUser NAME ...`, `trapsink HOST COMMUNITY`,
    # `trapsess -c COMMUNITY ...`, and `com2sec NAME SOURCE COMMUNITY`
    r"\bsecurityname\b|(?:authentication|privacy)-mode \S+|\bcreateUser \S+|"
    r"\b(?:trap2?|inform)sink \S+|\btrapsess\b|\bcom2sec6?(?: -Cn \S+)? \S+ \S+|"
    # RADIUS dynamic-author `client ADDR server-key KEY`, VRRP
    # `auth-type simple-text-auth KEY`, OSPFv3 `authentication ipsec spi N
    # md5 KEY` and `encryption ipsec spi N esp ...`, LDAP `bindpw` (also
    # inside a longer name such as `ldap_bind_pw`)
    r"\bserver-key\b|(?:simple-text|md5)-auth\b|"
    r"(?:authentication|encryption) ipsec spi \d+|bind[-_]?pw\b|"
    # IKEv2 `authentication remote pre-share key`, DMVPN, ASA failover
    r"pre-?shared?[- ]key|nhrp authentication|failover key|"
    # FortiOS: `set <name> ENC <ciphertext>`, `set key`, `set auth-pwd`,
    # `set md5-keys 1 ...`
    # ENC is case-sensitive and spaced: `enc-algorithms=aes-256-cbc` and
    # `set enc-algorithm aes256` are IPsec proposals, not secrets
    r"(?-i:\bENC )|\bset key\b|\bkey\s+(?:ENC|7|0)\b|-pwd\b|md5-keys?\b|"
    # Huawei/H3C `... cipher <ciphertext>`: a bare cipher word, never
    # `cipher-suite` or `ciphers`; an algorithm after it is redacted too
    r"\bcipher(?![\w-])|"
    # AireOS `config radius auth add N ADDR PORT ascii SECRET`
    r"radius (?:auth|acct) add \S+ \S+ \S+ (?:ascii|hex)\b|"
    # API keys and tokens: PAN-OS `api-key`, YAML `api_key:`, JSON
    # `"apiKey":`, `token:`, `Authorization: Bearer`, Arista TerminAttr
    # `-cvauth=key,...`
    r"api[-_ ]?key|(?<![a-z0-9])token(?![a-z0-9])|\bbearer\b|cvauth=\w+,|"
    # WireGuard and INI `PrivateKey =`, `PresharedKey =`, `private_key:`
    r"(?:private|preshared)[-_ ]?key|"
    # netplan WireGuard `private: <key>`, a secret-named XML attribute
    # `key="..."`, INI `pass = ...` and `pwd=...`
    r"\bprivate\s*[:=]|\bkey\s*=\s*[\"']|\b(?:pass|pwd)\s*[:=])",
    re.I)
# Known limits: a ppp chap-secrets line (`user * "secret" *`) names no
# keyword, nor does a schemeless proxy `user:pass@host`, and a short
# token in a URL path (under 16 characters) stays readable.
#
# Modular-crypt hashes: an id that starts with a digit ($1$, $5$, $6$,
# $2b$, Junos $9$, Cisco $7$), or a letter id of two or more characters
# ($apr1$, $argon2id$, $pbkdf2-sha256$, $scrypt$, $sha512$, any case)
# or yescrypt's $y$, followed by a salt and a hash. A one-letter id other
# than y, or two $-fields alone, stays text: `$a$b$c`, `$HOME$PATH`. A
# false positive is cheap, since the keyword rules still run on the line.
HASH_PAT = re.compile(
    r"\$\d+\w*\$\S+|\$(?:[a-z][a-z0-9-]{1,15}|y)\$[^\s$]+\$\S+", re.I)
# Huawei/VRP ciphertext between its own delimiters, wherever it sits
CIPHER_PAT = re.compile(r"%\^%#\S{1,512}?%\^%#|%@%@\S{1,512}?%@%@|%\$%\$\S{1,512}?%\$%\$")
# key material outside XML: a long unbroken base64 run on one line, such
# as an IOS `crypto pki import ... pkcs12 data <base64>`. redact_xml's
# blob rule covers element content; this is its line-level twin. 80
# characters passes a SHA-256 hex digest (64); hex is base64 alphabet, so
# a longer digest, and an SSH public key, are redacted too (accepted).
LINE_BLOB_PAT = re.compile(r"[A-Za-z0-9+/]{80,}={0,2}")
# a URL: scheme, optional userinfo, host, then its path, query, fragment
URL_PAT = re.compile(
    r"(?<![a-z0-9+.-])([a-z][a-z0-9+.-]*://)([^/\s'\"<>]*@)?([^/\s'\"<>?#]*)"
    r"([^\s'\"<>]*)", re.I)
# a path or query segment that can be a token: webhook URLs carry theirs
# in the path (hooks.slack.com/services/T../B../<token>)
_TOKENISH = re.compile(r"[A-Za-z0-9_-]{16,}")
# elements whose whole content is a secret that redact_xml's tag words
# (shared with the stored history, which these never change) don't name.
# The attribute run stops at the next opener too, as in redact_xml, so a
# run of unclosed openers is scanned once.
SCRUB_TAGS = re.compile(r"<((?:\w+[-_])?(?:subscription|licen[cs]e)\w*)"
                        r"(\s(?:[^<>]|<(?![\w-]++[\s>]))*+)?>"
                        r"([^<]+)</\1\s*>", re.I)
# what may follow a keyword without being a secret: closing tags, quotes,
# punctuation, and a placeholder or stored stamp an earlier rule already left
_HARMLESS_REST = re.compile(
    r"</?[\w:.-]*>|<redacted[^>]*>|\bredacted(?::[0-9a-f]{8})?\b|[\s\"';,=:>]")
# a SCRUB_TAGS element whose content an earlier rule already redacted
_PLACEHOLDER = re.compile(r"redacted(?::[0-9a-f]{8})?")


def _mark(secret: str, key: bytes | None) -> str:
    """What replaces a secret in a line: a keyed stamp of it, or the constant.
    The rules below leave either one alone the next time."""
    return f"<{stamp(secret, key)}>" if key else "<redacted>"


def _scrub_urls(line: str, key: bytes | None = None) -> tuple[str, bool]:
    """Every URL with its userinfo masked, and its path and query dropped
    when either could carry a token: any query, or a path segment of 16
    or more letters, digits, '-', or '_'."""
    hit = False

    def one(m: re.Match) -> str:
        nonlocal hit
        scheme, userinfo, host, rest = m.groups()
        # the userinfo runs to the last '@', as hide_userinfo reads it
        hidden = f"{_mark(userinfo, key)}@" if userinfo and key else "***@"
        masked = scheme + (hidden if userinfo else "") + host
        hit = hit or bool(userinfo)
        if "?" in rest or _TOKENISH.search(rest):
            hit = True
            return masked + "/" + _mark(rest, key)
        return masked + rest

    return URL_PAT.sub(one, line), hit
# any PEM key block, private or not: RSA/EC/ENCRYPTED PRIVATE KEY, an
# OpenVPN static key, a PGP key block. Every gap is bounded, so a marker
# search is linear in the line: an unbounded `.*?` after each BEGIN/END word
# rescanned the rest of the line per word, and a long one-line config full
# of "end" took seconds. The bare form (no dashes) is only tried on a line
# that says PRIVATE KEY at all.
_PEM_MARK = re.compile(r"-----(BEGIN|END) [^-\n]{0,80}?\bKEY\b[^-\n]{0,40}-----", re.I)
_BARE_MARK = re.compile(r"\b(BEGIN|END)\b[^\n]{0,64}?(?-i:PRIVATE KEY)", re.I)


def _key_markers(line: str) -> tuple[bool, str | None]:
    """(whether the line opens a key block anywhere, the kind of its last
    marker: 'BEGIN', 'END', or None)."""
    found = list(_PEM_MARK.finditer(line))
    if "PRIVATE KEY" in line:
        found += _BARE_MARK.finditer(line)
    if not found:
        return False, None
    kinds = [m.group(1).upper() for m in found]
    last = max(found, key=lambda m: m.start()).group(1).upper()
    return "BEGIN" in kinds, last


_LINE_END = re.compile(r"\r\n|\r|\n")


def _config_lines(text: str) -> list[str]:
    """A config's lines, ended by \\n, \\r\\n, or \\r, as str.splitlines() ends
    them, but never by the other breaks that it knows (\\x0b, \\x0c,
    \\x1c-\\x1e, \\x85, U+2028, U+2029), which a device's own text can hold:
    a secret's line stays one line, and the keyword rules redact the rest of
    it, never only the part before such a character."""
    lines = _LINE_END.split(text)
    if lines and lines[-1] == "":
        lines.pop()
    return lines


_JSON_SECRET_KEY = SECRET_KEY_RE


def _scrub_json_config(text: str, keep_stamps: bool) -> tuple[str, int] | None:
    """A JSON config (the Omada collector's composed snapshot) is scrubbed
    by key, then re-serialized as valid JSON: running the config-file line
    rules over pretty-printed JSON would replace a line whose key merely
    looks like a keyword (``rootProtect`` contains ``otp``) and leave
    invalid JSON. Returns None when `text` isn't JSON."""
    if not text.lstrip().startswith(("{", "[")):
        return None
    try:
        obj = json.loads(text)
    except (ValueError, RecursionError):
        return None
    if not isinstance(obj, dict) or "source" not in obj:
        return None
    count = 0

    def placeholder(value: object) -> object:
        nonlocal count
        if value in (None, ""):
            return value
        if (isinstance(value, str) and keep_stamps
                and _PLACEHOLDER.fullmatch(value)):
            return value
        if isinstance(value, str) and _PLACEHOLDER.fullmatch(value):
            return value
        count += 1
        return "redacted"

    def walk(value: object, secret: bool) -> object:
        nonlocal count
        if isinstance(value, dict):
            pair_secret = (isinstance(value.get("name"), str)
                           and bool(_JSON_SECRET_KEY.search(value["name"])))
            out = {}
            for k, v in value.items():
                name = str(k)
                out[name] = walk(
                    v, secret or bool(_JSON_SECRET_KEY.search(name))
                    or (pair_secret and name == "value"))
            return out
        if isinstance(value, list):
            return [walk(v, secret) for v in value]
        if secret:
            return placeholder(value)
        if isinstance(value, str):
            cleaned, n = _scrub_plain(value)
            count += n
            return cleaned
        return value

    try:
        cleaned = walk(obj, False)
    except RecursionError:
        return None
    out = json.dumps(cleaned, indent=2, sort_keys=True, ensure_ascii=False)
    if text.endswith("\n"):
        out += "\n"
    return out, count


def _scrub_plain(text: str, keep_stamps: bool = False,
                 key: bytes | None = None) -> tuple[str, int]:
    """Redact secrets from a device config; returns (scrubbed text, count).
    Secret-bearing XML elements (a config.xml Oxidized backed up from a
    firewall) go through the same element rules as patchbay's own firewall
    history first; then each line is checked for secret keywords. The
    count is what this call redacted, not what capture already had.

    The stamps patchbay's history carries become the constant placeholder
    unless `keep_stamps`: text that leaves the host must not carry them,
    since a short stamp of a weak secret can be tested against guesses by
    anyone who also holds the key. Only the /configs pages keep them, so a
    rotated secret still reads as a change there. Callers go through
    config_view.shown_text, which picks.

    With `key`, each secret becomes a keyed stamp of itself, for text that
    goes into the stored history (config_document)."""
    if not keep_stamps:
        text = strip_stamps(text)
    text, redacted = redact_xml(text, key)

    def scrub_tag(m: re.Match) -> str:
        nonlocal redacted
        if _PLACEHOLDER.fullmatch(m.group(3)):
            return m.group(0)
        redacted += 1
        return m.group(0).replace(m.group(3), stamp(m.group(3), key) if key else "redacted")

    def mark(m: re.Match) -> str:
        return _mark(m.group(0), key)

    text = SCRUB_TAGS.sub(scrub_tag, text)
    out: list[str] = []
    in_key_block = False
    block: list[str] = []       # the lines of the key block that is open
    for line in _config_lines(text):
        opens, last = _key_markers(line)
        if in_key_block or opens:
            if not in_key_block:
                redacted += 1
                block = []
                out.append("<redacted: private key block>")
            block.append(line)
            if key:
                out[-1] = ""    # its stamp needs every line of the block
            # the line's LAST marker decides: a one-liner that ends its block
            # doesn't swallow what follows, and an END followed by another
            # BEGIN stays inside a block
            if last:
                in_key_block = last == "BEGIN"
            if key and not in_key_block:
                out[-1] = _mark("\n".join(block), key)
            continue
        line, hit = _scrub_urls(line, key)
        for pat in (LINE_BLOB_PAT, CIPHER_PAT):
            line, n = pat.subn(mark, line)
            hit = hit or bool(n)
        # a hash, then the keyword rules on what is left: a line can carry
        # both, such as a Junos `encrypted-password $6$...` followed by
        # `plain-text-password-value SECRET`
        line, hashed = HASH_PAT.subn(mark, line)
        redacted += bool(hashed)
        m = SECRET_PAT.search(line)
        if m and _HARMLESS_REST.sub("", line[m.end():]):
            start = m.start()
            # a keyword inside a longer word (a token that happens to
            # contain "secret") redacts from the word's start, or the
            # token's head would show
            while start and line[start - 1].isalnum():
                start -= 1
            end = m.end() if start == m.start() else start
            hidden = _mark(line[end:], key)
            out.append(line[:end].rstrip() + " " + hidden if end else hidden)
            hit = True
        else:
            out.append(line)
        redacted += hit
    if key and in_key_block:    # a block that never closed
        out[-1] = _mark("\n".join(block), key)
    return "\n".join(out), redacted


def scrub_config(text: str, keep_stamps: bool = False,
                 key: bytes | None = None) -> tuple[str, int]:
    """Redact secrets from a device config; returns (scrubbed text, count).
    JSON is scrubbed key-aware before the line/XML rules; everything else goes
    through `_scrub_plain`."""
    if not keep_stamps:
        text = strip_stamps(text)
    if text.lstrip().startswith(("{", "[")):
        done = _scrub_json_config(text, keep_stamps)
        if done is not None:
            return done
    return _scrub_plain(text, keep_stamps, key)


def _data_uri(body: bytes | str, ctype: str) -> str:
    raw = body.encode() if isinstance(body, str) else body
    return f"data:{ctype.split(';')[0]};base64,{base64.b64encode(raw).decode()}"


# a run of at least this many ports that differ only by name and MAC reads
# as one row (#296): the port that differs is what an outage needs to find
COLLAPSE_RUN = 3
# a port name's last number, at most nine digits so int() stays cheap and
# can't refuse a device-reported name; longer digits stay in the stem
_NUMBERED = re.compile(r"(.*?)(\d{1,9})")


def port_rows(ports: list[dict], views: dict, roles: dict, caps: dict,
              busy: set[str]) -> list[dict]:
    """One device's port table in the snapshot, in natural port order:
    rows of {label, p, vp, pr, cap, stale} for `_ui.port_cells`. `stale`
    is `device_view.port_stale`: no source has reported the port for 2
    hours, so it reads **not seen**, as on the device page (#491). A run of
    COLLAPSE_RUN or more consecutive idle ports (not up; same name stem,
    numbers one apart) that agree on status, speed, and VLANs, with no
    description or role, not stale, and not in `busy` (a cable, a
    remembered cable, an endpoint, or an open alert is on it), becomes one
    row labeled `first–last (n)`. Each port has its own MAC, so a run shows
    one only when they share it. The live pages keep a row per port."""
    def row(p: dict) -> dict:
        return {"label": p["name"], "p": p,
                "vp": device_view.for_port(views, p["name"]),
                "pr": device_view.for_port(roles, p["name"]),
                "cap": caps.get(p["name"]),
                "stale": device_view.port_stale(p)}

    def key(r: dict):
        """What a run must share, or None for a port that can't join one."""
        p, vp = r["p"], r["vp"]
        m = _NUMBERED.fullmatch(p["name"])
        if (not m or p["oper_status"] == "up" or p["description"] or r["pr"]
                or r["stale"] or device_view.in_use(busy, p["name"])):
            return None
        # a down port's last and rated speeds (#298) are in its Speed cell
        return (m.group(1), p["oper_status"], p["admin_status"], p["speed_bps"],
                p.get("last_speed_bps"), p.get("rated_speed_bps"),
                r["cap"], vp and (vp["mode"], vp["text"], vp["why"]))

    out: list[dict] = []
    run: list[dict] = []

    def flush() -> None:
        if len(run) < COLLAPSE_RUN:
            out.extend(run)
        else:
            first, last = run[0]["p"], run[-1]["p"]
            macs = {r["p"]["mac"] for r in run}
            out.append({**run[0], "label": f"{first['name']}–{last['name']} ({len(run)})",
                        "p": {**first, "mac": macs.pop() if len(macs) == 1 else "varies"},
                        "run": len(run)})
        run.clear()

    for p in sorted(ports, key=lambda p: natural(p["name"])):
        r = row(p)
        k = key(r)
        if run and k is not None and k == key(run[-1]) and (
                int(_NUMBERED.fullmatch(p["name"]).group(2))
                == int(_NUMBERED.fullmatch(run[-1]["p"]["name"]).group(2)) + 1):
            run.append(r)
            continue
        flush()
        if k is not None:
            run.append(r)
        else:
            out.append(r)
    flush()
    return out


# A LibreNMS that doesn't answer must not hold a break-glass snapshot hostage:
# an unreachable host fails in 3 s and the first failure ends graph fetching,
# while the 15 s read leaves room for a slow-rendering LibreNMS (a 24 h graph
# on a busy server) so the daily snapshot doesn't lose every graph.
GRAPH_TIMEOUT = httpx.Timeout(15.0, connect=3.0)


def generate(settings: Settings) -> str:
    """Render the snapshot HTML. Requires the web extra (jinja2/fastapi) —
    the generator reuses the live UI's graph builder, templates, and proxies."""
    from . import config_view, web  # deferred: fastapi, and config_view imports us

    conn = web._conn()
    try:
        db.init(conn)
        # Every read below names its table. Never add a generic dump: the
        # alert_* tables hold webhook URLs, which are credentials (ADR-0003
        # Decision 2), and test_transports proves none reaches this file.
        # a demo-seeded model gets a shareable banner instead of the
        # treat-as-sensitive one — nothing in it is real
        is_demo = db.get_state(conn, "demo_seed") == "1"
        graph = web.build_topology_graph(conn, settings)
        reporters = link_sources.read(conn)
        graph_json, peak_ready = web.topology_json(graph), graph["peak_ready"]
        # the routed view rides along (#50): same builder and template as
        # /routed, the way the map reuses the topology's
        routed_json = web._script_safe_json(routed.build_routed_graph(conn, settings))
        ages = web.source_ages(conn, settings)
        totals = web.device_totals(conn)   # frozen at generation, like ages
        devices = [dict(r) for r in device_view.as_shown(conn, conn.execute(
            "SELECT * FROM devices ORDER BY CASE role "
            "WHEN 'firewall' THEN 0 WHEN 'switch' THEN 1 WHEN 'hypervisor' THEN 2 "
            "WHEN 'ap' THEN 3 WHEN 'unmanaged-switch' THEN 4 ELSE 5 END, name"))]
        ports_by_dev: dict[str, list[dict]] = {}
        for r in conn.execute(
                "SELECT d.name AS dev, i.* FROM interfaces i "
                "JOIN devices d ON d.id = i.device_id ORDER BY i.ifindex, i.name"):
            # same visibility rule as the device page: physical and kernel
            # ports always, other logical ones only while up
            if port_kind(r["name"]) in ("physical", "kernel") or r["oper_status"] == "up":
                ports_by_dev.setdefault(r["dev"], []).append(dict(r))
        map_vars = reporters.for_map(conn)
        links = [dict(r) for r in conn.execute(
            "SELECT * FROM links ORDER BY a_device, a_interface")]
        # the 802.1Q column and its backup time, from the device page's own
        # builder (#294, #297)
        vlan_views = {dev: device_view.port_vlan_views(conn, dev, ports)
                      for dev, ports in ports_by_dev.items()}
        # ports a run can't swallow (#296) and no spare can be (#295): what
        # open alerts are about comes from `about` only, never a transport
        busy = device_view.busy_ports(conn)
        spares = spare_ports.for_snapshot(conn, settings)
        vlans = [dict(r) for r in conn.execute(
            "SELECT v.vid, v.name, COUNT(dv.device) AS devices FROM vlans v "
            "LEFT JOIN device_vlans dv ON dv.vid = v.vid "
            "GROUP BY v.vid ORDER BY v.vid")]
        subnets = [dict(r) for r in conn.execute("SELECT * FROM subnets ORDER BY cidr")]
        endpoints = [dict(r) for r in conn.execute(
            "SELECT * FROM endpoints ORDER BY hostname IS NULL, hostname, mac")]
        # every address of each endpoint and guest, as /clients and /guests
        # list them (#579)
        book = addresses.Book(conn)
        for e in endpoints:
            e["addrs"] = book.for_mac(e["mac"], e["ip"], e["source"])
        guest_addrs = {d["name"]: book.for_device(d["name"], d["mgmt_ip"], d["source"])
                       for d in devices if (d["parent"] or d["role"] == "vm")
                       and d["role"] != "unmanaged-switch"}
        gateways, gw_totals = current_gateways(conn), gateway_totals(conn)
        tunnels_by_dev: dict[str, list[dict]] = {}
        for r in conn.execute("SELECT * FROM tunnels ORDER BY device, type, name"):
            tunnels_by_dev.setdefault(r["device"], []).append(dict(r))
        n_ipam = conn.execute("SELECT COUNT(*) FROM ipam_addresses").fetchone()[0]
        # patchbay-held history (#23): the latest revision per device and
        # source. Stored text is redacted at capture (secret elements to
        # keyed stamps); below it goes through config_view.shown_text like
        # every other config text patchbay shows, which applies the line
        # rules capture doesn't and drops the stamps.
        fw_configs = [dict(r) for r in conn.execute(
            "SELECT device, source, text FROM config_revisions cr "
            "WHERE fetched_at = (SELECT MAX(fetched_at) FROM config_revisions "
            "WHERE device = cr.device AND source IS cr.source) ORDER BY device, source")]
    finally:
        conn.close()

    # 24h traffic graphs for every port that carries a known link — the ports
    # you actually reach for during an outage
    linked_ports: set[tuple[str, str]] = set()
    for l in links:
        for dev, iface in ((l["a_device"], l["a_interface"]),
                           (l["b_device"], l["b_interface"])):
            if iface and iface not in ("?", "") and not dev.startswith("unmanaged@"):
                linked_ports.add((dev, iface))
    graphs_by_dev: dict[str, list[dict]] = {}
    graphs_error: str | None = None
    unreadable = "patchbay can't read its saved credential"
    if "librenms" in settings.unusable:
        graphs_error = unreadable
    if settings.librenms_url and settings.librenms_token:
        for dev, iface in sorted(linked_ports):
            try:
                got = web.fetch_graph_image(settings, dev, iface, "port_bits", 24, 620,
                                            timeout=GRAPH_TIMEOUT)
            except web.GraphSourceError as e:
                # LibreNMS is down — the outage this file exists for. Skip
                # every remaining graph (one dead host costs one timeout, not
                # one per port) and say so where the graphs would be.
                graphs_error = str(e)
                break
            if got:
                graphs_by_dev.setdefault(dev, []).append(
                    {"iface": iface, "uri": _data_uri(*got)})
    # latest configs: patchbay-held revisions first, then Oxidized,
    # all scrubbed; an unreachable Oxidized (or one answering with
    # something other than JSON) means a snapshot without its configs and a
    # note saying why, never no snapshot.
    configs: list[dict] = []
    for fw in fw_configs:
        text, redacted = config_view.shown_text(fw["text"])
        # two sources can each store a config of one device (#643)
        several = sum(1 for x in fw_configs if x["device"] == fw["device"]) > 1
        configs.append({"name": fw["device"] + (f" ({fw['source']})" if several else ""),
                        "text": text,
                        "redacted": redacted, "lines": text.count("\n") + 1})
    configs_waiting = configs_broken = None
    configs_error = f"Oxidized: {unreadable}" if "oxidized" in settings.unusable else None
    if settings.oxidized_url:
        try:
            with web._ox_client(settings) as client:
                nodes = web._ox_nodes(client)
                if not isinstance(nodes, list) or not all(
                        isinstance(n, dict) for n in nodes):
                    raise TypeError("unexpected nodes.json shape")
                for node in nodes:
                    status = (node.get("last") or {}).get("status") or node.get("status")
                    if status != "success":
                        continue
                    full = node.get("full_name") or node.get("name")
                    current = config_view.ox_current(client, full)
                    if current is None:
                        continue
                    text, redacted = config_view.shown_text(current)
                    configs.append({"name": node.get("name") or full, "text": text,
                                    "redacted": redacted,
                                    "lines": text.count("\n") + 1})
        except (httpx.HTTPError, OSError, TypeError, AttributeError, ValueError,
                config_view.RepoProblem) as e:
            from . import config_backup
            from .config import environment

            with contextlib.closing(web._conn()) as conn:
                waits = config_backup.waiting_for(conn, environment(), settings, e)
            if waits and waits.broken:
                configs_broken = waits.text
            elif waits:
                configs_waiting = waits.text.rstrip(".")
            else:
                configs_error = config_view.ox_problem(e)

    for d in devices:
        d["ports"] = ports_by_dev.get(d["name"], [])
        views, roles = vlan_views.get(d["name"], ({}, {}))
        d["port_rows"] = port_rows(
            d["ports"], views, roles,
            {i: c for (dev, i), c in settings.capacities.items() if dev == d["name"]},
            busy.get(d["name"], set()))
        d["vlan_backup"] = device_view.oldest_backup(r["vp"] for r in d["port_rows"])
        d["spares"] = spares.get(d["name"], [])
        d["addrs"] = guest_addrs.get(d["name"])
        d["tunnels"] = tunnels_by_dev.get(d["name"], [])
        d["graphs"] = graphs_by_dev.get(d["name"], [])
        d["graphs_missing"] = bool(graphs_error) and not d["graphs"] and any(
            dev == d["name"] for dev, _ in linked_ports)

    d3_js = (Path(__file__).parent / "static" / "d3.v7.min.js").read_text(encoding="utf-8")
    # the UI typeface rides along as a data URI, so the snapshot is set in
    # the same face as the live pages with the network down
    font = (Path(__file__).parent / "static" / "fonts" / "ibm-plex-sans-latin-var.woff2").read_bytes()
    font_url = "data:font/woff2;base64," + base64.b64encode(font).decode()
    return web.templates.env.get_template("snapshot.html").render(
        graph_json=graph_json, routed_json=routed_json, peak_ready=peak_ready, d3_js=d3_js,
        graphs_error=graphs_error, generated=local_time(time.time()), ages=ages,
        devices=devices, links=links, vlans=vlans, subnets=subnets,
        endpoints=endpoints, gateways=gateways, gw_totals=gw_totals, configs=configs,
        configs_error=configs_error, configs_waiting=configs_waiting,
        configs_broken=configs_broken,
        n_ipam=n_ipam, is_demo=is_demo, font_url=font_url, totals=totals,
        tunnel_labels=web.TUNNEL_TYPE_LABEL, now=db.now(),
        link_label=reporters.label, source_titles=reporters.kinds.titles, **map_vars)


class DeliveryError(Exception):
    """The snapshot was written locally but couldn't be copied off-box. Raised
    only after the local file is safe, so callers report it without implying
    the snapshot was lost. `path` is that local file, when known."""

    path: Path | None = None


def write_snapshot(settings: Settings, out: str | None = None, *,
                   alert_keep: int | None = None, stamp: float | None = None) -> Path:
    """Generate and write. With no explicit path: timestamped file in the
    year folder of PATCHBAY_SNAPSHOT_DIR (#222), plus a stable
    patchbay-latest.html copy at the top level (a fixed name is what a sync
    target or reverse proxy wants to point at), pruning
    timestamped snapshots no PATCHBAY_SNAPSHOT_KEEP tier claims, then
    delivering to PATCHBAY_SNAPSHOT_DELIVER_DIR when one is configured.

    With `alert_keep` (#66), the file is an alert snapshot,
    patchbay-YYYYMMDD-HHMMSS-alert.html, and the alert snapshots beyond the
    newest `alert_keep` (0 = unlimited) are pruned in both directories. The
    tiers never see an alert snapshot, and the alert count never sees a
    tiered one (retention.py). `stamp` names the file from that time rather
    than the clock after rendering: an alert snapshot passes its claimed
    cooldown time, which no other claim shares to the second."""
    html = generate(settings)
    if out:
        path = Path(out)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(html, encoding="utf-8", newline="\n")
        return path
    d = Path(settings.snapshot_dir)
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    name = time.strftime("patchbay-%Y%m%d-%H%M%S"
                         + ("-alert" if alert_keep is not None else "") + ".html",
                         time.localtime(stamp))
    path = d / str(year_of(name)) / name
    _write_in_year_folder(path.parent, False, lambda: _write_private(path, html))
    _write_private(d / "patchbay-latest.html", html)
    move_into_year_folders(d)       # once the new snapshot is safe
    prune(settings, d, alert_keep)
    if settings.snapshot_deliver_dir:
        try:
            deliver(settings, path, alert_keep)
        except DeliveryError as e:
            e.path = path
            raise
    return path


def _write_private(path: Path, text: str) -> None:
    """Write a snapshot readable by its owner alone (#204): it describes the
    network. A temporary name, then a rename, so the file is never half
    written and a file already there, such as a patchbay-latest.html from
    an earlier release, doesn't keep its old mode. The temporary name is
    unique, because the web process and the poller can both be writing."""
    # mkstemp: mode 600, O_EXCL, a name no other writer holds
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".part")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _make_readable_dir(d: Path) -> None:
    """Create d and any missing parents readable by other users: under the
    process umask (077) they would be 700, and a sync client often runs as
    another user. Directories that already exist keep their modes."""
    missing = [p for p in (d, *d.parents) if not p.exists()]
    d.mkdir(parents=True, exist_ok=True)
    for p in missing:
        with contextlib.suppress(OSError):   # best effort, like the copies
            p.chmod(0o755)


def deliver(settings: Settings, path: Path, alert_keep: int | None = None) -> None:
    """Copy a finished snapshot to the off-box destination. Writes to a
    temporary name first and renames, so a half-copied 4 MB file is never
    what a sync client picks up. The layout is the local one: the
    timestamped copy in its year folder, patchbay-latest.html at the top.
    Unlike the local files and folders, the copies are readable by other
    users (files 0644, folders 0755): a sync client often runs as one."""
    dest = Path(settings.snapshot_deliver_dir or "")
    try:
        if not dest.is_dir():
            _make_readable_dir(dest)
        folder = dest / str(year_of(path.name))
        _write_in_year_folder(folder, True,
                              lambda: _deliver_copy(path, folder / path.name))
        _deliver_copy(path, dest / "patchbay-latest.html")
        move_into_year_folders(dest, readable=True)
        prune(settings, dest, alert_keep)
    except OSError as e:
        raise DeliveryError(f"{dest}: {e}") from e


def _deliver_copy(src: Path, target: Path) -> None:
    tmp = target.parent / f".{target.name}.part"
    shutil.copyfile(src, tmp)
    # best effort: on a share whose mount options set the owner (CIFS uid=,
    # NFS all_squash), only the mount decides the mode, and chmod fails
    # without making the copy unusable
    with contextlib.suppress(OSError):
        tmp.chmod(0o644)
    tmp.replace(target)


def prune(settings: Settings, d: Path, alert_keep: int | None = None) -> list[str]:
    """Delete the timestamped snapshots in one directory that no retention
    tier claims; returns the names removed. Each directory is judged on its
    own files, so a delivery share that missed a night still keeps its own
    first-of-month. An unparsed spec prunes nothing. With `alert_keep`, the
    alert snapshots beyond that count go too, judged on their own. Every
    year folder counts as one set (#222), so the tiers keep exactly the files
    a flat directory would, and a year folder pruning empties goes too. A
    file that can't be deleted, such as one in a year folder another user
    owns, is logged and left: it must not stop the delivery that follows."""
    names = list(snapshot_files(d))
    doomed = (classify(names, settings.snapshot_keep)[1]
              if settings.snapshot_keep is not None else [])
    if alert_keep is not None:
        doomed = doomed + alert_prunable(names, alert_keep)
    removed = []
    for name in doomed:
        try:
            remove_snapshot(d, name)
        except OSError as e:
            log.warning("snapshot not pruned: %s", e)
            continue
        removed.append(name)
    return removed


# -- one folder per year (#222) ------------------------------------------------
# Each timestamped snapshot, tiered or alert, sits in a folder named for the
# year its name carries; patchbay-latest.html stays at the top level, so
# whatever points at it doesn't change. Releases before this one wrote
# everything at the top level, and move_into_year_folders() moves those
# files on each write, so the move needs no step of its own.

_YEAR_FOLDER = re.compile(r"\d{4}")


def snapshot_files(d: Path) -> dict[str, Path]:
    """Every timestamped snapshot in d, tiered and alert: name -> path. One
    still at the top level, from an earlier release and not yet moved,
    counts too, so no snapshot drops out of the tiers or off /snapshots
    before the move; a name in both places resolves to its year folder. A
    file in another year's folder doesn't count, nor does a folder that is
    a symlink: neither is where the name says the file is. A year folder
    that can't be read is logged and skipped, which is safe for pruning:
    the tiers never keep fewer of the files they see because others are
    missing."""
    found: dict[str, Path] = {}
    if not d.is_dir():
        return found
    folders = []
    for p in d.iterdir():
        if year_of(p.name):
            found[p.name] = p
        elif _YEAR_FOLDER.fullmatch(p.name) and p.is_dir() and not p.is_symlink():
            folders.append(p)
    for folder in folders:
        try:
            entries = list(folder.iterdir())
        except FileNotFoundError:       # the other process pruned it away
            continue
        except OSError as e:
            log.warning("year folder not read: %s", e)
            continue
        found.update((p.name, p) for p in entries if year_of(p.name) == folder.name)
    return found


def snapshot_copies(d: Path, name: str) -> list[Path]:
    """The copies of the snapshot called `name` in d: in its year folder,
    then at the top level (patchbay-latest.html, or a file not yet moved).
    The folder comes from the name alone; callers that take a name from a
    URL match it against an allowlist first. A path whose symlinks lead out
    of its folder doesn't count."""
    base = d.resolve()
    year = year_of(name)
    copies = []
    # the top level first: a file the other process moves between the two
    # checks is then seen at least once
    for folder in ["", *([year] if year else [])]:
        p = d / folder / name
        if p.exists() and p.resolve().parent == base / folder:
            copies.insert(0, p)
    return copies


def read_snapshot(d: Path, name: str) -> bytes | None:
    """One snapshot's content, or None when d doesn't hold it."""
    for _ in range(2):      # again if the other process moved it just now
        for p in snapshot_copies(d, name):
            with contextlib.suppress(FileNotFoundError):
                return p.read_bytes()
    return None


def snapshot_size(d: Path, p: Path) -> int | None:
    """The size of a file snapshot_files(d) listed, or None when it is gone.
    The other process can move it into its year folder after the listing."""
    for q in (p, d / str(year_of(p.name)) / p.name):
        with contextlib.suppress(FileNotFoundError):
            return q.stat().st_size
    return None


def remove_snapshot(d: Path, name: str) -> None:
    """Delete every copy of one snapshot in d, then its year folder if that
    left the folder empty. A copy the other process removed first is fine.
    A symlink goes, never what it points at, and a year folder that is a
    symlink is left alone."""
    # the top level first, so a file the other process is moving is caught
    # in one place or the other
    (d / name).unlink(missing_ok=True)
    year = year_of(name)
    if year and (d / year).is_dir() and not (d / year).is_symlink():
        (d / year / name).unlink(missing_ok=True)
        _drop_if_empty(d / year)


def _drop_if_empty(folder: Path) -> None:
    with contextlib.suppress(OSError):      # not empty, or already gone
        folder.rmdir()


def move_into_year_folders(d: Path, readable: bool = False) -> list[str]:
    """The move on upgrade: rename each timestamped snapshot at the top
    level of d into its year folder, and return the names moved. A rename
    is atomic, so no reader sees a half-moved file. A file whose target
    already exists stays where it is, and so does everything else at the
    top level: patchbay-latest.html, another writer's .part file, any name
    that isn't a snapshot's. `readable` makes new folders readable by other
    users, as in the delivery directory.

    Safe to run on every write and from both processes at once: only one
    rename of a file succeeds. A file that can't move, such as one a share
    holds open, is logged and stays at the top level, where snapshot_files()
    still counts it; it must not cost the snapshot being written.

    The target check and the rename are two steps, and a rename replaces its
    target: a writer creating the same name, to the second, between the two
    would lose its file to the older one."""
    moved = []
    for p in list(d.iterdir()):
        year = year_of(p.name)
        if not year or p.is_symlink() or not p.is_file():
            continue
        target = d / year / p.name
        try:
            if os.path.lexists(target):
                continue
            _make_year_folder(target.parent, readable)
            os.rename(p, target)
        except OSError as e:
            # FileNotFoundError: the other process moved it first, or pruned
            # the folder away just now; a file still here moves next time
            if not isinstance(e, FileNotFoundError):
                log.warning("snapshot not moved into its year folder: %s: %s", p, e)
            if not target.parent.is_symlink():
                _drop_if_empty(target.parent)
            continue
        moved.append(p.name)
    return moved


def _make_year_folder(folder: Path, readable: bool) -> None:
    if folder.is_symlink():
        # readers refuse one, so a file written through it would disappear
        # from /snapshots and from pruning
        raise NotADirectoryError(f"{folder} is a symlink; a year folder must be "
                                 "a real directory")
    if readable:
        _make_readable_dir(folder)
    else:
        folder.mkdir(mode=0o700, exist_ok=True)


def _write_in_year_folder(folder: Path, readable: bool, write) -> None:
    """Create a year folder and write into it. The other process's prune
    removes a year folder it empties, and can do so between this one
    creating the folder and writing into it: create it again and retry."""
    for attempt in range(3):
        _make_year_folder(folder, readable)
        try:
            write()
            return
        except FileNotFoundError:
            if attempt == 2 or folder.is_dir():
                raise


def due_today(conn, settings: Settings) -> bool:
    """True when the daily snapshot time has passed and today's hasn't run.
    The poller is a fresh process each cycle, so 'has it run' lives in the DB."""
    if not settings.snapshot_at:
        return False
    try:
        hh, mm = (int(x) for x in settings.snapshot_at.split(":", 1))
    except ValueError:
        return False
    now = time.localtime()
    today = time.strftime("%Y-%m-%d", now)
    if db.get_state(conn, "snapshot_day") == today:
        return False
    return (now.tm_hour, now.tm_min) >= (hh, mm)


def mark_done(conn) -> None:
    db.set_state(conn, "snapshot_day", time.strftime("%Y-%m-%d"))


# -- snapshot on critical (#66, ADR-0003 Decision 7) --------------------------
# Off unless PATCHBAY_ALERT_SNAPSHOT is on. A crit alert that is raised or
# escalated takes a snapshot after the poll commits, routed or not (a
# silenced one produces no notification at all), at most once per
# PATCHBAY_ALERT_SNAPSHOT_COOLDOWN whatever raised it. The poller is a fresh
# process each cycle, so the cooldown's clock lives in app_state.

ALERT_LAST_KEY = "alert_snapshot_at"             # epoch of the last attempt
ALERT_LOG_KEY = "alert_snapshots"                # sidecar: file -> its cause
# the sidecar names at most this many causes per file, and remembers at
# most this many files: an unlimited keep count lists the oldest as unknown
ALERT_CAUSES_MAX = 5
ALERT_LOG_MAX = 200
_TRIGGER_KINDS = ("raise", "escalate")


def alert_triggers(notes) -> list:
    """The notifications that call for a snapshot: a crit raised, or an
    alert escalated to crit. Pass the engine's notes before routing: a crit
    routed `none` still takes one (the owner's call on #66), and a silenced
    alert (#62) yields no note, so it never does."""
    return [n for n in notes if n.kind in _TRIGGER_KINDS and n.severity == "crit"]


def alert_log(conn) -> dict[str, dict]:
    """The sidecar: alert snapshot file name -> {ts, alerts: [...]}."""
    raw = db.get_state(conn, ALERT_LOG_KEY)
    try:
        entries = json.loads(raw) if raw else []
    except ValueError:
        return {}
    if not isinstance(entries, list):
        return {}
    return {e["name"]: e for e in entries
            if isinstance(e, dict) and isinstance(e.get("name"), str)}


def _immediate(conn) -> None:
    """Take the write lock before reading: the poller and /ops/poll can run
    this at once, and a deferred read-check-write lets both through."""
    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")


def _claim_cooldown(conn, now: float, cooldown_min: int) -> float | None:
    """Atomically check and start the cooldown. Returns None when claimed,
    or the time the open window closes."""
    _immediate(conn)
    try:
        try:
            last = float(db.get_state(conn, ALERT_LAST_KEY) or 0)
        except ValueError:
            last = 0.0
        # at least a second even with no cooldown: the file is named from
        # the claimed second, so two claims must never share one
        window = max(cooldown_min * 60, 1)
        if now - last < window:
            conn.rollback()
            return last + window
        # the attempt starts the window, so a snapshot that keeps failing is
        # one failure event per cooldown, not one per poll
        db.set_state(conn, ALERT_LAST_KEY, repr(now))
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return None


def _log_alert_snapshot(conn, name: str, ts: float, triggers: list) -> None:
    # key, rule, severity, and the item's text: what the alerts page already
    # shows, never a transport or its URL. Under the write lock, so two
    # writers can't each drop the other's entry.
    causes = [{"key": n.key, "rule": n.rule, "kind": n.kind, "text": n.text[:200]}
              for n in triggers[:ALERT_CAUSES_MAX]]
    _immediate(conn)
    try:
        entries = [e for e in alert_log(conn).values() if e["name"] != name]
        entries.append({"name": name, "ts": ts, "alerts": causes,
                        "more": max(0, len(triggers) - ALERT_CAUSES_MAX)})
        db.set_state(conn, ALERT_LOG_KEY, json.dumps(entries[-ALERT_LOG_MAX:]))
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def take_alert_snapshot(settings: Settings, notes, *, now: float | None = None) -> list[str]:
    """Run after dispatch: when PATCHBAY_ALERT_SNAPSHOT is on, write an alert
    snapshot if `notes` holds a crit trigger and the cooldown has passed.
    When it is off, a crit trigger says so ("alert snapshot: off") rather
    than leaving no snapshot and no explanation (#118). Returns poll-output
    lines and never raises: a failure is recorded for the snapshot-failed
    rule (trigger `alert`) and the poll goes on."""
    triggers = alert_triggers(notes)
    if not triggers:
        return []
    if not settings.alert_snapshot:
        return ["[ok]   alert snapshot: off"]
    now = db.now() if now is None else now
    try:
        with db.connect(settings.db_path) as conn:
            until = _claim_cooldown(conn, now, settings.alert_snapshot_cooldown)
    except Exception as e:
        return [f"[warn] alert snapshot: {type(e).__name__}: {e}"]
    if until is not None:
        return ["[ok]   alert snapshot: in cooldown until "
                + local_time(until, "%H:%M")]

    lines: list[str] = []
    path: Path | None = None
    failure = None
    try:
        path = write_snapshot(settings, alert_keep=settings.alert_snapshot_keep or 0, stamp=now)
        lines.append(f"[ok]   alert snapshot: {path}")
    except DeliveryError as e:
        path = e.path
        lines.append(f"[warn] alert snapshot written but delivery failed: {e}")
        failure = (e, "undelivered")
    except Exception as e:
        lines.append(f"[warn] alert snapshot failed: {e}")
        failure = (e, "failed")
    try:
        with db.connect(settings.db_path) as conn:
            if failure:
                db.record_snapshot_failure(conn, failure[0], kind=failure[1],
                                           trigger="alert")
                conn.commit()
            if path is not None:
                _log_alert_snapshot(conn, path.name, now, triggers)
    except Exception as e:
        lines.append(f"[warn] alert snapshot record: {type(e).__name__}: {e}")
    return lines
