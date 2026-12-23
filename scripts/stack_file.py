"""Generate the stack files, and the Podman unit bundle, from their one template
(#337, #344).

    python scripts/stack_file.py           # write compose.yaml, compose.app.yaml, quadlet/
    python scripts/stack_file.py --check   # exit 1 if any of them is out of date
    python scripts/stack_file.py --bundle patchbay-quadlet.tar.gz
                                           # also write the release asset

stack/compose.template.yaml holds both files. A block between `#@ full` and
`#@ end` is only in compose.yaml (patchbay and its engines); one between
`#@ app` and `#@ end` is only in compose.app.yaml (the two patchbay services).
The marker lines themselves appear in neither. Three placeholders are filled:

- `@REVISION@`: the stack revision, `patchbay.stack.REVISION`
- `@TAG@`: the default image tag: `latest` before 1.0, then the major tag
  (`1`), which the image build publishes from 1.0.0 (ADR-0006)
- nothing else: an `@WORD@` left over is an error

Run it with the checkout's code on the path, as CI does:
`PYTHONPATH=src python scripts/stack_file.py`. The release workflow attaches
the outputs to each release, after the same --check.

The unit bundle (`quadlet/`, and the release asset `patchbay-quadlet.tar.gz`
that holds the same files) is the full stack file as Podman Quadlet units.
The generator reads the rendered full file, so the two paths can't give a
service different roles, images, volumes, networks, or environment. It reads
only the YAML that the template uses (see `load_yaml`) and stops with an error
at anything else, so a change to the template that the bundle can't express
fails the check instead of shipping a bundle that lacks it. How a Compose key
becomes a Quadlet key is in `unit_for`.

The bundle needs Podman 4.9 or later, with the netavark network backend
(`MIN_PODMAN`). It uses only the keys that Podman 4.9's Quadlet knows
(`CONTAINER_KEYS`); newer keys such as `Entrypoint=`, `GroupAdd=`,
`NetworkAlias=`, `StopTimeout=`, and `Notify=healthy` don't exist there, so
the same effect comes from `PodmanArgs=` and from `Network=NAME:alias=...`.
The unit names, the file names, and the Podman names of the volumes and
networks are part of the frozen layout (ADR-0006).
"""

from __future__ import annotations

import argparse
import copy
import gzip
import io
import re
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from patchbay import __version__  # noqa: E402
from patchbay.stack import REVISION  # noqa: E402

TEMPLATE = ROOT / "stack" / "compose.template.yaml"
OUTPUTS = {"full": ROOT / "compose.yaml", "app": ROOT / "compose.app.yaml"}
QUADLET_DIR = ROOT / "quadlet"
BUNDLE_NAME = "patchbay-quadlet.tar.gz"
_MARKER = re.compile(r"^\s*#@\s*(\w+)\s*$")
_LEFTOVER = re.compile(r"@[A-Z_]+@")


def default_tag(version: str) -> str:
    """The tag the files name when .env sets none. Major zero has no major
    tag, so before 1.0 it is `latest`."""
    major = int(version.split(".")[0])
    return "latest" if major == 0 else str(major)


def render(variant: str, template: str, version: str = __version__,
           revision: int = REVISION) -> str:
    """One stack file from the template's text."""
    if variant not in OUTPUTS:
        raise ValueError(f"unknown variant {variant!r}")
    out: list[str] = []
    block: str | None = None
    for n, line in enumerate(template.splitlines(keepends=True), 1):
        m = _MARKER.match(line)
        if m:
            word = m.group(1)
            if word == "end":
                if block is None:
                    raise ValueError(f"line {n}: #@ end without a block")
                block = None
            elif word in OUTPUTS:
                if block is not None:
                    raise ValueError(f"line {n}: #@ {word} inside a #@ {block} block")
                block = word
            else:
                raise ValueError(f"line {n}: unknown marker #@ {word}")
            continue
        if block is None or block == variant:
            out.append(line)
    if block is not None:
        raise ValueError(f"the #@ {block} block has no #@ end")
    text = ("".join(out).replace("@REVISION@", str(revision))
            .replace("@TAG@", default_tag(version)))
    left = _LEFTOVER.search(text)
    if left:
        raise ValueError(f"unknown placeholder {left.group(0)}")
    return text


# --- the unit bundle (#344) ---------------------------------------------------------------

MIN_PODMAN = "4.9"
ROOT_SERVICE = "patchbay"          # the one unit that starts, stops, and restarts the stack
ENV_FILE = "%E/patchbay/.env"      # %E: ~/.config rootless, /etc rootful. The guide touches it
# MYSQL_PASSWORD, which an existing install's init adopts as the monitoring database's
# password, has its own file that only the init unit reads. Compose passes it to init
# alone, so a unit must not give it to the other containers through the shared .env.
INIT_SERVICE = "init"
INIT_ENV_FILE = "%E/patchbay/init.env"

# What Podman 4.9's Quadlet accepts (pkg/systemd/quadlet at v4.9.0). The bundle
# may use these keys and no others; unit_for checks every key it emits.
CONTAINER_KEYS = frozenset({
    "AddCapability", "ContainerName", "DropCapability", "Environment", "EnvironmentFile", "Exec",
    "HealthCmd", "HealthInterval", "HealthRetries", "HealthStartPeriod", "HealthTimeout",
    "Image", "Network", "NoNewPrivileges", "PodmanArgs", "PublishPort", "Tmpfs", "Volume",
})
UNIT_KEYS = frozenset({"After", "Description", "PartOf", "Requires", "Wants"})
SERVICE_KEYS = frozenset({"ExecStartPre", "RemainAfterExit", "Restart", "RestartSec", "TimeoutStartSec",
                          "TimeoutStopSec", "Type"})
INSTALL_KEYS = frozenset({"WantedBy"})
VOLUME_KEYS = frozenset({"VolumeName"})
NETWORK_KEYS = frozenset({"Internal", "NetworkName"})
# the first image pull is part of a start, and the pull can be slow
START_TIMEOUT = "15min"

_SERVICE_KEYS = {"image", "command", "entrypoint", "environment", "volumes", "tmpfs", "ports",
                 "networks", "network_mode", "depends_on", "healthcheck", "security_opt",
                 "cap_drop", "cap_add", "group_add", "restart", "stop_grace_period"}
# Variables that the .env supplies to a container as itself: the unit reads
# the .env through EnvironmentFile=, so the Compose line has no unit line.
_PASSTHROUGH = {"TZ": "UTC"}
_VAR = re.compile(r"\$\{([A-Z_]+):-([^}]*)\}")
_KEY = re.compile(r"^([\w.<-]+):(?:\s+(.*))?$")
_PLAIN_WORD = re.compile(r"^[\w@%+=:,./-]+$")


class YamlError(ValueError):
    pass


def _cut_comment(line: str) -> str:
    quoted = False
    for i, c in enumerate(line):
        if c == '"' and (i == 0 or line[i - 1] != "\\"):
            quoted = not quoted
        elif c == "#" and not quoted and (i == 0 or line[i - 1] in " \t"):
            return line[:i].rstrip()
    return line.rstrip()


def _logical_lines(text: str) -> list[tuple[int, str, int]]:
    """(indent, text, line number) of each line with content. A flow list that
    runs over several lines becomes one."""
    out: list[tuple[int, str, int]] = []
    raw = text.splitlines()
    i = 0
    while i < len(raw):
        n = i + 1
        line = _cut_comment(raw[i])
        i += 1
        if not line.strip():
            continue
        if "\t" in line[:len(line) - len(line.lstrip())]:
            raise YamlError(f"line {n}: a tab indents")
        body = line.strip()
        while body.count("[") > body.count("]"):
            if i >= len(raw):
                raise YamlError(f"line {n}: a [ is never closed")
            body += " " + _cut_comment(raw[i]).strip()
            i += 1
        out.append((len(line) - len(line.lstrip()), body, n))
    return out


def _flow_items(inner: str, n: int) -> list[str]:
    items, cur, quoted = [], "", False
    for i, c in enumerate(inner):
        if c == '"' and (i == 0 or inner[i - 1] != "\\"):
            quoted = not quoted
        if c == "," and not quoted:
            items.append(cur)
            cur = ""
        else:
            cur += c
    if quoted:
        raise YamlError(f"line {n}: an unclosed quote in a list")
    if cur.strip() or items:
        items.append(cur)
    return [s.strip() for s in items]


def _scalar(text: str, anchors: dict, n: int):
    if text.startswith("*"):
        name = text[1:]
        if name not in anchors:
            raise YamlError(f"line {n}: *{name} has no anchor")
        return copy.deepcopy(anchors[name])
    if text.startswith("["):
        if not text.endswith("]"):
            raise YamlError(f"line {n}: text after a list")
        return [_scalar(s, anchors, n) for s in _flow_items(text[1:-1], n)]
    if text == "{}":
        return {}
    if text.startswith('"'):
        if len(text) < 2 or not text.endswith('"'):
            raise YamlError(f"line {n}: text after a quoted string")
        return text[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    if text[0] in "{'|>&!":
        raise YamlError(f"line {n}: unsupported YAML: {text!r}")
    return {"true": True, "false": False, "null": None, "~": None}.get(text, text)


def _mapping(lines: list, i: int, indent: int, anchors: dict):
    result: dict = {}
    merges: list = []
    while i < len(lines) and lines[i][0] == indent and not lines[i][1].startswith("- "):
        _, text, n = lines[i]
        m = _KEY.match(text)
        if not m:
            raise YamlError(f"line {n}: unsupported YAML: {text!r}")
        key, rest = m.group(1), (m.group(2) or "").strip()
        i += 1
        anchor = None
        if rest.startswith("&"):
            anchor, _, rest = rest[1:].partition(" ")
            rest = rest.strip()
        if rest == "":
            if i < len(lines) and lines[i][0] > indent:
                value, i = _block(lines, i, lines[i][0], anchors)
            else:
                value = None
        else:
            value = _scalar(rest, anchors, n)
        if anchor:
            anchors[anchor] = value
        if key == "<<":
            if not isinstance(value, dict):
                raise YamlError(f"line {n}: << merges a mapping")
            merges.append(value)
        else:
            result[key] = value
    if i < len(lines) and lines[i][0] > indent:
        raise YamlError(f"line {lines[i][2]}: unexpected indent")
    merged: dict = {}
    for m_ in reversed(merges):           # the first merge wins, as in YAML
        merged.update(m_)
    merged.update(result)
    return merged, i


def _sequence(lines: list, i: int, indent: int, anchors: dict):
    items: list = []
    while i < len(lines) and lines[i][0] == indent and (
            lines[i][1] == "-" or lines[i][1].startswith("- ")):
        _, text, n = lines[i]
        body = text[1:].strip()
        if body == "":
            raise YamlError(f"line {n}: an empty list item")
        if _KEY.match(body):               # "- key: value" opens a mapping
            lines[i] = (indent + 2, body, n)
            value, i = _mapping(lines, i, indent + 2, anchors)
        else:
            value, i = _scalar(body, anchors, n), i + 1
        items.append(value)
    return items, i


def _block(lines: list, i: int, indent: int, anchors: dict):
    if lines[i][1] == "-" or lines[i][1].startswith("- "):
        return _sequence(lines, i, indent, anchors)
    return _mapping(lines, i, indent, anchors)


def load_yaml(text: str) -> dict:
    """The YAML of the stack file, and nothing more: block mappings and lists,
    flow lists, double-quoted and bare scalars, anchors, `*alias`, and `<<`
    merges. Scalars stay strings except true, false, and null. Anything else
    raises YamlError, because a construct the loader doesn't know could change
    what a unit means."""
    lines = _logical_lines(text)
    if not lines:
        return {}
    value, i = _block(lines, 0, lines[0][0], {})
    if i != len(lines):
        raise YamlError(f"line {lines[i][2]}: unsupported YAML: {lines[i][1]!r}")
    if not isinstance(value, dict):
        raise YamlError("the file isn't a mapping")
    return value


def service_descriptions(text: str) -> dict[str, str]:
    """The first sentence of the comment above each service."""
    out: dict[str, str] = {}
    in_services = False
    comment: list[str] = []
    for line in text.splitlines():
        if re.match(r"^\S", line):
            in_services = line.startswith("services:")
        stripped = line.strip()
        if in_services and line.startswith("  #"):
            comment.append(stripped.lstrip("# ").strip())
            continue
        m = re.match(r"^  ([\w.-]+):\s*$", line) if in_services else None
        if m and comment:
            words = " ".join(comment)
            out[m.group(1)] = re.split(r"\.(?:\s|$)", words, maxsplit=1)[0].strip()
        comment = []
    return out


def _resolve(value: str, what: str) -> str:
    """A Compose value with each ${NAME:-default} replaced by its default.
    Quadlet doesn't substitute variables, so the bundle has the defaults, and a
    drop-in changes them (the guide, #348)."""
    out = _VAR.sub(lambda m: m.group(2), value)
    if "$" in out:
        raise ValueError(f"{what}: an interpolation that the bundle can't resolve: {value!r}")
    return out


def _word(value: str) -> str:
    """A word of an Exec= line, quoted the way systemd reads it."""
    if _PLAIN_WORD.match(value):
        return value
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _seconds(value: str, what: str) -> int:
    m = re.fullmatch(r"(\d+)([sm])", value)
    if not m:
        raise ValueError(f"{what}: unsupported duration {value!r}")
    return int(m.group(1)) * (60 if m.group(2) == "m" else 1)


def unit_stem(service: str) -> str:
    return ROOT_SERVICE if service == ROOT_SERVICE else f"{ROOT_SERVICE}-{service}"


def _networks(name: str, svc: dict) -> list[tuple[str, list[str]]]:
    """(network, aliases) per network. Compose names each service on each of
    its networks, plus the aliases that the file lists."""
    if svc.get("network_mode") not in (None, "none"):
        raise ValueError(f"{name}: network_mode {svc['network_mode']!r}")
    spec = svc.get("networks", ["default"])
    if isinstance(spec, list):
        spec = {net: None for net in spec}
    out = []
    for net, cfg in spec.items():
        extra = (cfg or {}).get("aliases", [])
        if set(cfg or {}) - {"aliases"}:
            raise ValueError(f"{name}: network {net}: unsupported keys")
        out.append((net, [name] + [a for a in extra if a != name]))
    return out


def unit_for(name: str, svc: dict, desc: str, version: str, revision: int,
             oneshots: set[str], others: list[str], declared_volumes: set[str],
             internal: set[str]) -> str:
    """One .container file from one service of the full stack file."""
    unknown = set(svc) - _SERVICE_KEYS
    if unknown:
        raise ValueError(f"{name}: the bundle doesn't know the key {sorted(unknown)[0]!r}")
    stem = unit_stem(name)
    unit: list[tuple[str, str]] = []
    cont: list[tuple[str, str]] = []
    serv: list[tuple[str, str]] = []

    unit.append(("Description", f"patchbay: {desc}" if desc else f"patchbay: {name}"))
    cont.append(("ContainerName", stem))

    image = svc["image"]
    if "${" in image:                       # patchbay's own tags: the release's
        image = image.split(":${", 1)[0] + ":" + version
    image = _resolve(image, name)
    first = image.split("/")[0]
    if "/" not in image:                    # Podman 4.9 resolves a short name
        image = f"docker.io/library/{image}"      # through shortnames.conf: spell it out
    elif "." not in first and ":" not in first and first != "localhost":
        image = f"docker.io/{image}"
    cont.append(("Image", image))

    entry = svc.get("entrypoint")
    command = list(svc.get("command") or [])
    args: list[str] = []                    # PodmanArgs=, one per line
    if entry:
        # 4.9 has no Entrypoint=. Podman takes a plain word as the whole entrypoint
        # and gives it the Exec= words, which is what a longer list means.
        args.append(f"--entrypoint={entry[0]}")
        command = list(entry[1:]) + command
    if command:
        cont.append(("Exec", " ".join(_word(w) for w in command)))

    for key, value in (svc.get("environment") or {}).items():
        value = str(value)
        m = _VAR.fullmatch(value)
        if m and _PASSTHROUGH.get(key) == m.group(2) and m.group(1) == key:
            continue
        if key == "MYSQL_PASSWORD":
            if name != INIT_SERVICE or value != "${MYSQL_PASSWORD:-}":
                raise ValueError(f"{name}: MYSQL_PASSWORD is for {INIT_SERVICE} alone, through {INIT_ENV_FILE}")
            continue
        cont.append(("Environment", f"{key}={_word(_resolve(value, name))}"))
    env_file = INIT_ENV_FILE if name == INIT_SERVICE else ENV_FILE
    cont.append(("EnvironmentFile", env_file))

    for vol in svc.get("volumes") or []:
        parts = _resolve(vol, name).split(":", 2)
        if len(parts) < 2:
            raise ValueError(f"{name}: volume {vol!r} has no mount point")
        src = parts[0]
        if "/" in src or src.startswith("."):
            raise ValueError(f"{name}: volume {vol!r} isn't a named volume by default")
        if src not in declared_volumes:
            raise ValueError(f"{name}: volume {src!r} isn't declared")
        cont.append(("Volume", ":".join([f"{unit_stem(src)}.volume"] + parts[1:])))
    for path in svc.get("tmpfs") or []:
        cont.append(("Tmpfs", path))

    if svc.get("network_mode") == "none":
        cont.append(("Network", "none"))
    else:
        for net, aliases in _networks(name, svc):
            cont.append(("Network", f"{unit_stem(net)}.network:"
                         + ",".join(f"alias={a}" for a in aliases)))
    for port in svc.get("ports") or []:
        if not isinstance(port, dict):
            raise ValueError(f"{name}: a port in the short form")
        ip = _resolve(port.get("host_ip", ""), name)
        spec = f"{_resolve(str(port['published']), name)}:{port['target']}/{port.get('protocol', 'tcp')}"
        cont.append(("PublishPort", f"{ip}:{spec}" if ip else spec))

    for opt in svc.get("security_opt") or []:
        if opt != "no-new-privileges:true":
            raise ValueError(f"{name}: security_opt {opt!r}")
        cont.append(("NoNewPrivileges", "true"))
    for cap in svc.get("cap_drop") or []:
        cont.append(("DropCapability", cap))
    for cap in svc.get("cap_add") or []:
        cont.append(("AddCapability", cap))
    for gid in svc.get("group_add") or []:
        args.append(f"--group-add={gid}")       # 4.9 has no GroupAdd=

    hc = svc.get("healthcheck")
    if hc:
        if hc.get("disable"):
            cont.append(("HealthCmd", "none"))
        else:
            test = hc["test"]
            if test[0] != "CMD" or any(re.search(r"\s", w) for w in test[1:]):
                raise ValueError(f"{name}: a healthcheck test that the bundle can't pass on")
            cont.append(("HealthCmd", " ".join(test[1:])))
            for key, ukey in (("interval", "HealthInterval"), ("timeout", "HealthTimeout"),
                              ("retries", "HealthRetries"), ("start_period", "HealthStartPeriod")):
                if key in hc:
                    cont.append((ukey, str(hc[key])))
            if set(hc) - {"test", "interval", "timeout", "retries", "start_period"}:
                raise ValueError(f"{name}: unsupported healthcheck keys")

    # Quadlet orders starts and nothing more: After= doesn't wait for health. The
    # engines' own images wait for what they need (their DB_TIMEOUT, the config
    # backup engine's device list, patchbay's LibreNMS wait), and Restart= covers
    # the rest. A hard Requires= would stop a dependent for good when its
    # dependency restarts, so only a one-shot that must finish first gets one.
    for dep, cfg in (svc.get("depends_on") or {}).items():
        cond = (cfg or {}).get("condition", "service_started")
        unit.append(("Requires" if cond == "service_completed_successfully" else "Wants",
                     f"{unit_stem(dep)}.service"))
        unit.append(("After", f"{unit_stem(dep)}.service"))
    if name == ROOT_SERVICE:
        for other in others:
            unit.append(("Wants", f"{unit_stem(other)}.service"))
    else:
        unit.append(("PartOf", f"{unit_stem(ROOT_SERVICE)}.service"))

    restart = svc.get("restart", "no")
    if name in oneshots:
        serv += [("Type", "oneshot"), ("RemainAfterExit", "yes")]
    elif restart == "unless-stopped":
        serv += [("Restart", "always"), ("RestartSec", "5s")]
    elif restart != "no":
        raise ValueError(f"{name}: restart {restart!r}")
    # Podman stops with an error when --env-file names a missing file, and the
    # .env is optional: make it before the container starts
    # (umask 077: the file may come to hold a password, so nobody else reads it)
    serv.append(("ExecStartPre", "/bin/sh -c 'umask 077; mkdir -p \"%E/patchbay\" && touch \""
                 + env_file + "\"'"))
    # The .network unit's service stays active after someone deletes its network,
    # so Requires= doesn't run it again (#668). Each start creates a missing one;
    # --ignore leaves an existing network as it is. Not through RemainAfterExit=no
    # in the .network file: Podman 4.9 and 5.0 overwrite that key.
    # The leading - lets the start go on if this fails, such as where podman is
    # in another folder: podman run then reports a network that is missing.
    if svc.get("network_mode") != "none":
        for net, _ in _networks(name, svc):
            flag = "--internal " if net in internal else ""
            serv.append(("ExecStartPre", f"-/usr/bin/podman network create --ignore {flag}{unit_stem(net)}"))
    serv.append(("TimeoutStartSec", START_TIMEOUT))
    if "stop_grace_period" in svc:
        grace = _seconds(svc["stop_grace_period"], name)
        args.append(f"--stop-timeout={grace}")     # 4.9 has no StopTimeout=
        serv.append(("TimeoutStopSec", str(grace + 30)))
    cont += [("PodmanArgs", a) for a in args]

    groups = [("Unit", unit, UNIT_KEYS), ("Container", cont, CONTAINER_KEYS),
              ("Service", serv, SERVICE_KEYS)]
    if name == ROOT_SERVICE:
        groups.append(("Install", [("WantedBy", "default.target")], INSTALL_KEYS))
    return _file(f"{stem}.container", revision, version, groups)


def _file(filename: str, revision: int, version: str, groups: list) -> str:
    out = [f"# patchbay stack revision {revision}, release {version}, for Podman {MIN_PODMAN} or later.",
           "# Don't edit this file: a release replaces it. Podman 5.0 and later read a",
           f"# drop-in, {filename}.d/local.conf, which an upgrade keeps. Podman 4.9 has",
           "# no drop-ins: keep a full copy of this file in a directory that Quadlet reads",
           "# before the one that holds this file (the first file of a name wins):",
           "# rootless, install into /etc/containers/systemd/users/UID and copy to",
           "# ~/.config/containers/systemd; rootful, install into",
           "# /usr/share/containers/systemd and copy to /etc/containers/systemd.",
           "# Generated from stack/compose.template.yaml by scripts/stack_file.py.", ""]
    for group, pairs, allowed in groups:
        bad = [k for k, _ in pairs if k not in allowed]
        if bad:
            raise ValueError(f"{filename}: [{group}] {bad[0]} isn't a key of Podman {MIN_PODMAN}")
        out.append(f"[{group}]")
        out += [f"{k}={v}" for k, v in pairs]
        out.append("")
    return "\n".join(out)


def render_bundle(template: str, version: str = __version__,
                  revision: int = REVISION) -> dict[str, str]:
    """The unit files, by file name, from the template's full stack file."""
    full = render("full", template, version, revision)
    doc = load_yaml(full)
    descriptions = service_descriptions(full)
    services = {n: s for n, s in doc["services"].items() if "profiles" not in s}
    if ROOT_SERVICE not in services:
        raise ValueError(f"no {ROOT_SERVICE} service")
    declared = set(doc.get("volumes") or {})
    oneshots = {dep for s in services.values()
                for dep, cfg in (s.get("depends_on") or {}).items()
                if (cfg or {}).get("condition") == "service_completed_successfully"}
    internal = {n for n, cfg in (doc.get("networks") or {}).items() if (cfg or {}).get("internal")}
    files: dict[str, str] = {}
    used_networks: set[str] = set()
    for name, svc in services.items():
        others = [n for n in services if n != ROOT_SERVICE]
        files[f"{unit_stem(name)}.container"] = unit_for(
            name, svc, descriptions.get(name, ""), version, revision, oneshots, others, declared,
            internal)
        if svc.get("network_mode") != "none":
            used_networks.update(n for n, _ in _networks(name, svc))
    for vol in declared:
        files[f"{unit_stem(vol)}.volume"] = _file(
            f"{unit_stem(vol)}.volume", revision, version,
            [("Volume", [("VolumeName", unit_stem(vol))], VOLUME_KEYS)])
    declared_networks = set(doc.get("networks") or {}) | {"default"}
    if used_networks - declared_networks:
        raise ValueError(f"networks that the file doesn't declare: {sorted(used_networks - declared_networks)}")
    for net in sorted(used_networks):
        pairs = [("NetworkName", unit_stem(net))]
        if net in internal:
            pairs.append(("Internal", "true"))
        files[f"{unit_stem(net)}.network"] = _file(
            f"{unit_stem(net)}.network", revision, version, [("Network", pairs, NETWORK_KEYS)])
    return dict(sorted(files.items()))


def bundle_archive(files: dict[str, str]) -> bytes:
    """The release asset: the unit files at the top level, so that
    `tar -xz -C ~/.config/containers/systemd` puts them where Quadlet looks.
    The bytes depend on the files alone: the same files make the same archive."""
    raw = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w", format=tarfile.USTAR_FORMAT) as tar:
            for fname, text in sorted(files.items()):
                data = text.encode("utf-8")
                info = tarfile.TarInfo(fname)
                info.size, info.mode, info.mtime = len(data), 0o644, 0
                tar.addfile(info, io.BytesIO(data))
    return raw.getvalue()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true",
                        help="change nothing; exit 1 if a file is out of date")
    parser.add_argument("--bundle", metavar="PATH",
                        help=f"also write the unit bundle's release asset ({BUNDLE_NAME}) to PATH")
    args = parser.parse_args(argv)
    template = TEMPLATE.read_text(encoding="utf-8")
    wanted: dict[Path, str] = {path: render(variant, template) for variant, path in OUTPUTS.items()}
    units = render_bundle(template)
    wanted.update({QUADLET_DIR / fname: text for fname, text in units.items()})
    extra = sorted(p for p in QUADLET_DIR.glob("*")
                   if p.suffix in (".container", ".volume", ".network") and p not in wanted) \
        if QUADLET_DIR.is_dir() else []
    stale = []
    for path, text in wanted.items():
        current = path.read_text(encoding="utf-8") if path.exists() else None
        if current == text:
            continue
        if args.check:
            stale.append(path.name if path.parent == ROOT else f"{path.parent.name}/{path.name}")
        else:
            path.parent.mkdir(exist_ok=True)
            path.write_text(text, encoding="utf-8")
            print(f"wrote {path.name}")
    for path in extra:
        if args.check:
            stale.append(f"{path.parent.name}/{path.name} (no longer generated)")
        else:
            path.unlink()
            print(f"removed {path.name}")
    if stale:
        print(f"out of date: {', '.join(stale)}. Run: PYTHONPATH=src python "
              f"scripts/stack_file.py, and commit the result.", file=sys.stderr)
        return 1
    if args.bundle:
        Path(args.bundle).write_bytes(bundle_archive(units))
    return 0


if __name__ == "__main__":
    sys.exit(main())
