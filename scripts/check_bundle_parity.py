"""Check the Podman unit bundle against the stack file as Compose reads it (#345).

    python scripts/check_bundle_parity.py
    python scripts/check_bundle_parity.py --compose compose.yaml --quadlet quadlet

The bundle and the stack file come from one template, but a template can still
give one path something that the other lacks, and the generator's own mapping
(`stack_file.unit_for`) is only as good as its author's reading of Compose.
This check reads both outputs from the other side: it takes the stack file
through `docker compose config --format json`, which is Compose's own reading
with no .env, takes the committed units from `quadlet/`, turns each into the
same flat list of facts, and compares them service by service.

Every fact that differs fails the check and names the service and the field
(`monitor-db: volume[/data]: compose ..., unit ...`), unless it is in
`ALLOWED`, which gives the service, the field, both values, and the reason.
An entry matches only that exact pair of values, so a difference that grows
still fails, and an entry that no longer matches anything fails too, so the
list can't outlive its reason. A service in the stack file with no unit fails
(except one in a profile, which the bundle leaves out by design), and so does a
unit with no service.

What it compares, per service: the image; each environment variable; the
volumes (named, bind, and tmpfs) with their mount points and read-only flags;
the published ports; the networks, with the aliases on each; the network mode;
the capabilities dropped, no-new-privileges, the user, and the groups added;
the entrypoint and the command; the stop timeout; the health check; the restart
policy; what the service waits for; and that each start creates its missing
networks. For the stack: the volumes and the
networks that exist, and whether a network is internal. A key of either side
that the check doesn't know is itself a difference, so a new `privileged: true`
or `Mount=` can't pass unseen.

The check needs Docker Compose. It reads the files as they are in the checkout:
`stack_file.py --check` (the step before it in CI) makes sure that they match
the template.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

import stack_file as gen  # noqa: E402

ROOT = gen.ROOT
STACK = "(stack)"          # the pseudo-service for facts about the volumes and networks themselves
MISSING = "(none)"         # a fact that one side doesn't have

# --- the allowed differences ----------------------------------------------------------------
# (service, field, compose value, unit value, reason). The values are exact: see the module doc.

TAG = gen.__version__
_OWN_IMAGES = {
    "patchbay": "ghcr.io/dsmorgan/patchbay", "poller": "ghcr.io/dsmorgan/patchbay",
    "init": "ghcr.io/dsmorgan/patchbay",
    "monitor": "ghcr.io/dsmorgan/patchbay-monitor", "monitor-poller": "ghcr.io/dsmorgan/patchbay-monitor",
    "config-backup": "ghcr.io/dsmorgan/patchbay-config-backup",
}
_TZ_SERVICES = ("poller", "patchbay", "init", "monitor-db", "monitor-cache", "monitor",
                "monitor-poller", "config-backup")

ALLOWED: list[tuple[str, str, str, str, str]] = (
    # The stack file's image tag is a variable with a default; a unit can't substitute one.
    [(svc, "image", f"{repo}:{gen.default_tag(TAG)}", f"{repo}:{TAG}",
      "the stack file defaults to the moving tag (PATCHBAY_VERSION / PATCHBAY_ENGINES); "
      "the bundle names this release, because Quadlet has no variables")
     for svc, repo in sorted(_OWN_IMAGES.items())]
    # The .env: every unit reads it whole through EnvironmentFile=, while Compose
    # reads it only to fill the variables that the file names.
    + [(svc, "env_file", MISSING, gen.ENV_FILE,
        "Quadlet has no ${VAR:-default}: each unit reads the optional .env as the container's "
        "environment, so a key of it reaches every container, not just the one that the stack "
        "file passes it to. MYSQL_PASSWORD is the one key that mustn't: it goes in init.env")
       for svc in sorted(_TZ_SERVICES) if svc != gen.INIT_SERVICE]
    + [(gen.INIT_SERVICE, "env_file", MISSING, gen.INIT_ENV_FILE,
        "init's MYSQL_PASSWORD (the adopted password) comes from init.env, which no other unit "
        "reads; the unit doesn't read the shared .env")]
    + [(svc, "env[TZ]", "UTC", MISSING,
        "TZ is the .env's key and defaults to UTC in the stack file; the unit gets it through "
        "EnvironmentFile= and has no line of its own, so with no .env the container's own "
        "default (UTC) applies")
       for svc in sorted(_TZ_SERVICES)]
    + [("init", "env[MYSQL_PASSWORD]", "", MISSING,
        "MYSQL_PASSWORD reaches init through init.env (EnvironmentFile=); the stack file's "
        "empty default has no unit line"),
       # Quadlet 4.9 orders starts and nothing more (Notify=healthy is Podman 5.3).
       ("monitor", "waits_for[monitor-db]", "service_healthy", "service_started",
        "Quadlet 4.9 can't wait for a health check, so the unit starts after monitor-db; the "
        "monitoring engine's image waits for its database (DB_TIMEOUT) and Restart= covers the rest"),
       ("monitor-poller", "waits_for[monitor-db]", "service_healthy", "service_started",
        "Quadlet 4.9 can't wait for a health check, so the unit starts after monitor-db; the "
        "monitoring engine's image waits for its database (DB_TIMEOUT) and Restart= covers the rest")]
)


# --- Compose's side -------------------------------------------------------------------------

# the keys of a service that the check reads; any other key with a value is a difference
_COMPOSE_KEYS = {"image", "command", "entrypoint", "environment", "volumes", "tmpfs", "ports",
                 "networks", "network_mode", "depends_on", "healthcheck", "security_opt",
                 "cap_drop", "cap_add", "group_add", "user", "restart", "stop_grace_period", "profiles"}


def compose_config(path: Path) -> dict:
    """`docker compose config --format json` for one file, with no .env and none of
    the stack's variables from this environment."""
    env = {k: v for k, v in os.environ.items()
           if k in ("PATH", "HOME", "DOCKER_CONFIG", "DOCKER_HOST", "XDG_RUNTIME_DIR")}
    with tempfile.TemporaryDirectory() as scratch:
        (Path(scratch) / "compose.yaml").write_bytes(path.read_bytes())
        out = subprocess.run(
            ["docker", "compose", "--env-file", os.devnull, "--profile", "*", "config", "--format", "json"],
            cwd=scratch, env=env, capture_output=True, text=True, timeout=120)
    if out.returncode != 0:
        raise SystemExit(f"docker compose config failed:\n{out.stderr}")
    return json.loads(out.stdout)


def seconds(value) -> int | str:
    """A duration as Compose or a unit writes it: 10s, 1m0s, 15min, or nanoseconds."""
    if isinstance(value, int):
        return value // 1_000_000_000
    m = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)(?:min|m))?(?:(\d+)s)?", str(value))
    if not m or not any(m.groups()):
        return str(value)
    h, mi, s = (int(g or 0) for g in m.groups())
    return h * 3600 + mi * 60 + s


def norm_image(image: str) -> str:
    """Podman 4.9 needs a full name, so a unit says docker.io/library/mariadb where
    the stack file says mariadb. Both mean the same image."""
    for prefix in ("docker.io/library/", "docker.io/"):
        if image.startswith(prefix):
            return image[len(prefix):]
    return image


def unit_image(image: str) -> str:
    """The unit's image, read as Podman 4.9 would: a name with no registry goes through
    its short-name search, which is what a unit must not rely on, so it never equals
    the stack file's name."""
    if image.startswith("docker.io/library/"):
        return image[len("docker.io/library/"):]
    first = image.split("/")[0]
    if "/" not in image or ("." not in first and ":" not in first and first != "localhost"):
        return f"(no registry) {image}"
    return image


def compose_facts(name: str, svc: dict, oneshots: set[str]) -> dict[str, object]:
    f: dict[str, object] = {"image": norm_image(svc["image"])}
    for k, v in svc.items():
        if k not in _COMPOSE_KEYS and v not in (None, [], {}, "", False):
            f[f"unhandled[{k}]"] = json.dumps(v, sort_keys=True)
    f["env_file"] = MISSING
    for k, v in (svc.get("environment") or {}).items():
        f[f"env[{k}]"] = "" if v is None else str(v)
    for v in svc.get("volumes") or []:
        kind = v["type"]
        extra = sorted(k for k in v if k not in ("type", "source", "target", "read_only", "volume", "bind", "tmpfs")
                       ) + [k for k in ("bind", "tmpfs") if v.get(k)] + [k for k in ("volume",) if v.get(k)]
        f[f"volume[{v['target']}]"] = (kind, v.get("source", ""), bool(v.get("read_only")), tuple(extra))
    for path in svc.get("tmpfs") or []:
        f[f"volume[{path}]"] = ("tmpfs", "", False, ())
    for p in svc.get("ports") or []:
        f[f"port[{p['target']}/{p.get('protocol', 'tcp')}]"] = (p.get("host_ip", ""), str(p["published"]))
    mode = svc.get("network_mode")
    f["network_mode"] = mode or MISSING
    if not mode:
        spec = svc.get("networks") or {"default": None}
        for net, cfg in spec.items():
            f[f"network[{net}]"] = tuple(sorted({name, *((cfg or {}).get("aliases") or [])}))
    f["cap_drop"] = tuple(sorted(svc.get("cap_drop") or []))
    f["cap_add"] = tuple(sorted(svc.get("cap_add") or []))
    f["no_new_privileges"] = "no-new-privileges:true" in (svc.get("security_opt") or [])
    other_opts = [o for o in svc.get("security_opt") or [] if o != "no-new-privileges:true"]
    if other_opts:
        f["unhandled[security_opt]"] = ",".join(other_opts)
    f["user"] = svc.get("user") or MISSING
    f["group_add"] = tuple(sorted(str(g) for g in svc.get("group_add") or []))
    entry = svc.get("entrypoint") or []
    f["entrypoint"] = entry[0] if entry else MISSING
    f["argv"] = tuple(entry[1:]) + tuple(svc.get("command") or [])
    f["stop_timeout"] = seconds(svc["stop_grace_period"]) if svc.get("stop_grace_period") else MISSING
    hc = svc.get("healthcheck")
    if hc and hc.get("disable"):
        f["healthcheck"] = "disabled"
    elif hc:
        f["healthcheck"] = tuple(hc["test"][1:]) if hc["test"][0] == "CMD" else ("shell", *hc["test"])
        for key in ("interval", "timeout", "retries", "start_period"):
            f[f"healthcheck.{key}"] = seconds(hc[key]) if key != "retries" and key in hc else hc.get(key, MISSING)
    restart = svc.get("restart", "no")
    f["restart"] = {"unless-stopped": "always", "no": "no"}.get(restart, restart)
    f["oneshot"] = name in oneshots
    if f["stop_timeout"] != MISSING:
        f["stop_timeout_unit_margin"] = 30      # systemd's TimeoutStopSec= is the grace plus 30 s
    f["part_of_root"] = name != gen.ROOT_SERVICE
    for dep, cfg in (svc.get("depends_on") or {}).items():
        f[f"waits_for[{dep}]"] = (cfg or {}).get("condition", "service_started")
    return f


# --- the unit side --------------------------------------------------------------------------

def read_ini(text: str) -> dict[str, dict[str, list[str]]]:
    out: dict[str, dict[str, list[str]]] = {}
    group = None
    for line in text.splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        if line.startswith("["):
            group = out.setdefault(line.strip().strip("[]"), {})
        else:
            key, _, value = line.partition("=")
            group.setdefault(key, []).append(value)
    return out


def logical(stem_name: str) -> str:
    """patchbay-monitor-db -> monitor-db; patchbay -> patchbay."""
    return stem_name[len(gen.ROOT_SERVICE) + 1:] if stem_name != gen.ROOT_SERVICE else stem_name


def _ref(ref: str, suffix: str) -> str:
    """`patchbay-data.volume` -> `data`."""
    return logical(ref[:-len(suffix)]) if ref.endswith(suffix) else ref


_HANDLED_CONTAINER = {"ContainerName", "Image", "Exec", "Environment", "EnvironmentFile", "Volume", "Tmpfs",
                      "Network", "PublishPort", "NoNewPrivileges", "DropCapability", "AddCapability", "PodmanArgs",
                      "HealthCmd", "HealthInterval", "HealthTimeout", "HealthRetries", "HealthStartPeriod"}


_HANDLED_SERVICE = {"Restart", "RestartSec", "Type", "RemainAfterExit", "ExecStartPre",
                    "TimeoutStartSec", "TimeoutStopSec"}
_HANDLED_UNIT = {"Description", "After", "Requires", "Wants", "PartOf"}


def unit_facts(name: str, ini: dict, depends: dict[str, str]) -> dict[str, object]:
    c = ini.get("Container", {})
    u = ini.get("Unit", {})
    s = ini.get("Service", {})
    f: dict[str, object] = {"image": unit_image(c["Image"][0]) if c.get("Image") else MISSING}
    for k in c:
        if k not in _HANDLED_CONTAINER:
            f[f"unhandled[{k}]"] = "|".join(c[k])
    f["env_file"] = ",".join(c.get("EnvironmentFile", [])) or MISSING
    for e in c.get("Environment", []):
        k, _, v = e.partition("=")
        f[f"env[{k}]"] = v
    for v in c.get("Volume", []):
        src, _, rest = v.partition(":")
        target, _, opts = rest.partition(":")
        opt_list = [o for o in opts.split(",") if o]
        extra = tuple(sorted(o for o in opt_list if o not in ("ro", "rw")))
        if src.endswith(".volume"):
            f[f"volume[{target}]"] = ("volume", _ref(src, ".volume"), "ro" in opt_list, extra)
        else:
            f[f"volume[{target}]"] = ("bind", src, "ro" in opt_list, extra)
    for path in c.get("Tmpfs", []):
        f[f"volume[{path}]"] = ("tmpfs", "", False, ())
    for p in c.get("PublishPort", []):
        spec, _, proto = p.partition("/")
        parts = spec.split(":")
        ip, pub, target = (parts if len(parts) == 3 else ["", *parts])
        f[f"port[{target}/{proto or 'tcp'}]"] = (ip, pub)
    f["network_mode"] = MISSING
    for n in c.get("Network", []):
        if n == "none":
            f["network_mode"] = "none"
            continue
        ref, _, opts = n.partition(":")
        aliases = tuple(sorted(o[len("alias="):] for o in opts.split(",") if o.startswith("alias=")))
        f[f"network[{_ref(ref, '.network')}]"] = aliases
    f["cap_drop"] = tuple(sorted(c.get("DropCapability", [])))
    f["cap_add"] = tuple(sorted(c.get("AddCapability", [])))
    f["no_new_privileges"] = c.get("NoNewPrivileges") == ["true"]
    args = c.get("PodmanArgs", [])
    f["user"] = MISSING
    f["entrypoint"] = MISSING
    f["stop_timeout"] = MISSING
    groups = []
    for a in args:
        if a.startswith("--group-add="):
            groups.append(a.split("=", 1)[1])
        elif a.startswith("--entrypoint="):
            f["entrypoint"] = a.split("=", 1)[1]
        elif a.startswith("--stop-timeout="):
            f["stop_timeout"] = int(a.split("=", 1)[1])
        elif a.startswith("--user="):
            f["user"] = a.split("=", 1)[1]
        else:
            f[f"unhandled[PodmanArgs {a.split('=')[0]}]"] = a
    f["group_add"] = tuple(sorted(groups))
    f["argv"] = tuple(shlex.split(c["Exec"][0])) if c.get("Exec") else ()
    if c.get("HealthCmd") == ["none"]:
        f["healthcheck"] = "disabled"
    elif c.get("HealthCmd"):
        f["healthcheck"] = tuple(shlex.split(c["HealthCmd"][0]))
        for key, ukey in (("interval", "HealthInterval"), ("timeout", "HealthTimeout"),
                          ("retries", "HealthRetries"), ("start_period", "HealthStartPeriod")):
            v = c.get(ukey, [MISSING])[0]
            f[f"healthcheck.{key}"] = v if v == MISSING else (int(v) if key == "retries" else seconds(v))
    f["restart"] = {"always": "always"}.get((s.get("Restart") or ["no"])[0], (s.get("Restart") or ["no"])[0])
    f["oneshot"] = s.get("Type") == ["oneshot"]
    f["part_of_root"] = u.get("PartOf") == [f"{gen.ROOT_SERVICE}.service"]
    for k in s:
        if k not in _HANDLED_SERVICE:
            f[f"unhandled[Service {k}]"] = "|".join(s[k])
    for k in u:
        if k not in _HANDLED_UNIT:
            f[f"unhandled[Unit {k}]"] = "|".join(u[k])
    if f["stop_timeout"] != MISSING:
        f["stop_timeout_unit_margin"] = (int(s.get("TimeoutStopSec", ["0"])[0]) - f["stop_timeout"]
                                         if s.get("TimeoutStopSec") else MISSING)
    after = {x[:-len(".service")] for x in u.get("After", [])}
    requires = {x[:-len(".service")] for x in u.get("Requires", [])}
    wants = {x[:-len(".service")] for x in u.get("Wants", [])}
    for stem_dep in after:
        kind = "service_completed_successfully" if stem_dep in requires else "service_started"
        f[f"waits_for[{logical(stem_dep)}]"] = kind
    # a Requires=/Wants= without After= doesn't order a start, so it isn't a dependency
    for stem_dep in (requires | wants) - after:
        if name != gen.ROOT_SERVICE:
            f[f"unhandled[unordered dependency {logical(stem_dep)}]"] = "Wants/Requires without After"
    return f


# --- the comparison -------------------------------------------------------------------------

def _show(v) -> str:
    return v if isinstance(v, str) else repr(v)


def check(compose: dict, quadlet: Path, allowed=None) -> tuple[list[str], list[str]]:
    """(failures, the allowed differences that applied). Each failure names the service
    and the field."""
    allowed = ALLOWED if allowed is None else allowed
    failures: list[str] = []
    used: set[int] = set()
    applied: list[str] = []
    allow = {(a[0], a[1]): (i, a) for i, a in enumerate(allowed)}

    def differ(svc: str, field: str, cv, uv) -> None:
        entry = allow.get((svc, field))
        if entry and entry[1][2] == cv and entry[1][3] == uv:
            used.add(entry[0])
            applied.append(f"{svc}: {field}: {_show(cv)} -> {_show(uv)}: {entry[1][4]}")
            return
        failures.append(f"{svc}: {field}: compose {_show(cv)}, unit {_show(uv)}")

    services = compose["services"]
    in_profile = {n for n, s in services.items() if s.get("profiles")}
    services = {n: s for n, s in services.items() if n not in in_profile}
    oneshots = {dep for s in services.values() for dep, cfg in (s.get("depends_on") or {}).items()
                if (cfg or {}).get("condition") == "service_completed_successfully"}

    files = {p.name: read_ini(p.read_text()) for p in sorted(quadlet.iterdir())
             if p.suffix in (".container", ".volume", ".network")}
    units = {logical(n[:-len(".container")]): ini for n, ini in files.items() if n.endswith(".container")}
    for n in sorted(in_profile & set(units)):
        failures.append(f"{n}: has a unit, but its service is in a profile (the bundle leaves those out)")
    for n in sorted(set(services) - set(units)):
        failures.append(f"{n}: the stack file has this service and the bundle has no unit for it")
    for n in sorted(set(units) - set(services)):
        failures.append(f"{n}: the bundle has this unit and the stack file has no service for it")

    for name in sorted(set(services) & set(units)):
        want = compose_facts(name, services[name], oneshots)
        have = unit_facts(name, units[name], {})
        name_ok = units[name].get("Container", {}).get("ContainerName") == [gen.unit_stem(name)]
        if not name_ok:
            failures.append(f"{name}: ContainerName isn't {gen.unit_stem(name)}")
        for field in sorted(set(want) | set(have)):
            cv, uv = want.get(field, MISSING), have.get(field, MISSING)
            if field.startswith("healthcheck.") and cv == uv:
                continue
            if cv != uv:
                differ(name, field, cv, uv)

    # the volumes and networks themselves
    c_vols, c_nets = set(compose.get("volumes") or {}), set(compose.get("networks") or {})
    u_vols = {logical(n[:-len(".volume")]) for n in files if n.endswith(".volume")}
    u_nets = {logical(n[:-len(".network")]) for n in files if n.endswith(".network")}
    for v in sorted(c_vols | u_vols):
        differ_if = (v in c_vols) != (v in u_vols)
        if differ_if:
            differ(STACK, f"volume[{v}]", "declared" if v in c_vols else MISSING,
                   "declared" if v in u_vols else MISSING)
        elif files[f"{gen.unit_stem(v)}.volume"].get("Volume", {}).get("VolumeName") != [gen.unit_stem(v)]:
            failures.append(f"{STACK}: volume[{v}]: VolumeName isn't {gen.unit_stem(v)}")
    for n in sorted(c_nets | u_nets):
        have_c, have_u = n in c_nets, n in u_nets
        if have_c != have_u:
            differ(STACK, f"network[{n}]", "declared" if have_c else MISSING, "declared" if have_u else MISSING)
            continue
        ini = files[f"{gen.unit_stem(n)}.network"].get("Network", {})
        cv = bool((compose["networks"][n] or {}).get("internal"))
        uv = ini.get("Internal") == ["true"]
        if cv != uv:
            differ(STACK, f"network[{n}].internal", cv, uv)
        if ini.get("NetworkName") != [gen.unit_stem(n)]:
            failures.append(f"{STACK}: network[{n}]: NetworkName isn't {gen.unit_stem(n)}")

    # any other key of a volume or network, on either side, is a difference
    for kind, top in (("volume", compose.get("volumes") or {}), ("network", compose.get("networks") or {})):
        for n, cfg in top.items():
            for k, v in (cfg or {}).items():
                if k not in ("name", "internal") and v not in (None, {}, [], False):
                    failures.append(f"{STACK}: {kind}[{n}]: compose sets {k}={_show(v)}, which the bundle doesn't carry")
    for fname, ini in files.items():
        if fname.endswith((".volume", ".network")):
            sect = "Volume" if fname.endswith(".volume") else "Network"
            known = {"VolumeName"} if sect == "Volume" else {"NetworkName", "Internal"}
            for k in ini.get(sect, {}):
                if k not in known:
                    failures.append(f"{STACK}: {fname}: unhandled key {k}")
            for g in ini:
                if g != sect:
                    failures.append(f"{STACK}: {fname}: unhandled section [{g}]")

    # MYSQL_PASSWORD is init's alone (Compose gives it to no other service). Never allowed.
    for name, ini in units.items():
        c = ini.get("Container", {})
        files_read = c.get("EnvironmentFile", [])
        if name == gen.INIT_SERVICE:
            if files_read != [gen.INIT_ENV_FILE]:
                failures.append(f"{name}: must read {gen.INIT_ENV_FILE} and nothing else, has {files_read}")
        else:
            if gen.INIT_ENV_FILE in files_read:
                failures.append(f"{name}: MYSQL_PASSWORD reaches it: it reads {gen.INIT_ENV_FILE}")
            if any(e.startswith("MYSQL_PASSWORD") for e in c.get("Environment", [])):
                failures.append(f"{name}: MYSQL_PASSWORD reaches it: an Environment= line sets it")
        pre = " ".join(ini.get("Service", {}).get("ExecStartPre", []))
        want = gen.INIT_ENV_FILE if name == gen.INIT_SERVICE else gen.ENV_FILE
        if "umask 077" not in pre or f'touch "{want}"' not in pre:
            failures.append(f"{name}: ExecStartPre must create {want} under umask 077")

    # a unit creates each of its networks if it's missing, as the .network unit would (#668)
    for name in sorted(set(services) & set(units)):
        svc = services[name]
        nets = [] if svc.get("network_mode") else list(svc.get("networks") or {"default": None})
        want_create = sorted(
            "-/usr/bin/podman network create --ignore "
            + ("--internal " if ((compose.get("networks") or {}).get(n) or {}).get("internal") else "")
            + gen.unit_stem(n) for n in nets)
        got_create = sorted(e for e in units[name].get("Service", {}).get("ExecStartPre", [])
                            if "network create" in e)
        if got_create != want_create:
            failures.append(f"{name}: ExecStartPre must create its networks: want {want_create}, has {got_create}")

    # Podman ignores the image's HEALTHCHECK, so the units of the services that run
    # patchbay's image carry it (#348): the same command and timings as the Dockerfile.
    image_hc = dockerfile_healthcheck()
    for name in sorted(n for n, o in _OWN_IMAGES.items() if o == "ghcr.io/dsmorgan/patchbay"
                       and n != gen.INIT_SERVICE):
        c = units.get(name, {}).get("Container", {})
        got = (tuple(shlex.split(c["HealthCmd"][0])) if c.get("HealthCmd") else None,
               *(seconds(c[k][0]) if k in c else MISSING
                 for k in ("HealthInterval", "HealthTimeout", "HealthStartPeriod")),
               int(c["HealthRetries"][0]) if "HealthRetries" in c else MISSING)
        if got != image_hc:
            failures.append(f"{name}: the unit's health check {_show(got)} isn't the Dockerfile's "
                            f"HEALTHCHECK {_show(image_hc)}")

    for i, a in enumerate(allowed):
        if i not in used:
            failures.append(f"allowed difference that no longer exists: {a[0]}: {a[1]}: "
                            f"{_show(a[2])} -> {_show(a[3])} (remove it from ALLOWED)")
    return failures, applied


def dockerfile_healthcheck() -> tuple:
    """The Dockerfile's HEALTHCHECK as (command words, interval, timeout, start period,
    retries), in seconds."""
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8").replace("\\\n", " ")
    m = re.search(r"^HEALTHCHECK\s+(.*?)\s+CMD\s+(\[.*\])\s*$", text, re.M)
    if not m:
        raise SystemExit("the Dockerfile has no HEALTHCHECK ... CMD [...]")
    opts = dict(re.findall(r"--([\w-]+)=(\S+)", m.group(1)))
    return (tuple(json.loads(m.group(2))), seconds(opts["interval"]), seconds(opts["timeout"]),
            seconds(opts["start-period"]), int(opts["retries"]))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--compose", type=Path, default=gen.OUTPUTS["full"])
    parser.add_argument("--quadlet", type=Path, default=gen.QUADLET_DIR)
    parser.add_argument("-v", "--verbose", action="store_true", help="list the allowed differences")
    args = parser.parse_args(argv)
    failures, applied = check(compose_config(args.compose), args.quadlet)
    if args.verbose or failures:
        for line in applied:
            print(f"allowed  {line}")
    for line in failures:
        print(f"DIFFERS  {line}", file=sys.stderr)
    if failures:
        print(f"{len(failures)} difference(s) between {args.compose.name} and {args.quadlet.name}/. "
              "Fix the template or the generator, or, for a difference that is intended, add it "
              "to ALLOWED in scripts/check_bundle_parity.py with its reason.", file=sys.stderr)
        return 1
    print(f"the bundle matches {args.compose.name} ({len(applied)} allowed differences)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
