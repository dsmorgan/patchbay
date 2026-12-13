"""`patchbay stack check` (#343): read an earlier compose file's resolved
configuration, say which of the three layouts it is, and print what moving to
the stack file needs: the `.env` lines, a `compose.override.yaml` for what the
stack file doesn't cover, what changes, what can't be mapped, and what must
stop the move.

The image has no YAML parser, and a compose file is not plain YAML anyway:
anchors, `${VAR}` substitution, short-form ports and volumes, and a
`.env` beside it all change what a service gets. So the command reads what
Compose itself resolved:

    docker compose -f docker-compose.stack.yml config --format json \\
        | docker run --rm -i --network none --entrypoint patchbay IMAGE \\
          stack check --dir "$PWD" -

JSON is the one format the standard library reads, `--format json` is in
Compose 2.20.1 (the stack file's baseline), and the result is what the
containers get today. The command only reads that text: it opens no file
except the one named, writes nothing, and connects to nothing, not even to
the Docker socket. It never prints a secret: the values of variables whose
names look like passwords or tokens stay out of its output.

The three layouts (docs/plan/install-lifecycle.md, "Move an existing
install"): patchbay alone (`docker-compose.example.yml`), the public stack
(`docker-compose.stack.yml`), and either of those customized.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

# the stack file's services, by the role of the earlier service
NEW_NAME = {"web": "patchbay", "poller": "poller", "monitor": "monitor",
            "dispatcher": "monitor-poller", "db": "monitor-db",
            "cache": "monitor-cache", "oxidized": "config-backup"}

DEFAULT_PORT = "8113"
CONTAINER_PORT = 8080
DB_FAMILY = "10.11"                 # what the stack file's monitor-db runs
FIRST_RELEASE = (0, 36, 0)          # the first release with the stack file's init service
ORACLE = "/home/oxidized/.config/oxidized"
STOCK_DB_COMMAND = ["--innodb-file-per-table=1", "--lower-case-table-names=0",
                    "--character-set-server=utf8mb4", "--collation-server=utf8mb4_unicode_ci"]

# a name that looks like a secret's; PW and PIN only as a whole part of the
# name (SMTP_PW, ADMIN_PW2, not SPIN)
SECRET_NAME = re.compile(r"PASS|SECRET|TOKEN|KEY|CRED|AUTH|COMMUNITY|PRIVATE|PWD|PSK|COOKIE"
                         r"|SESSION|BEARER|SALT|HASH|SIG|OTP|JWT|CERT"
                         r"|PW(?:[^A-Z]|$)|(?:^|[^A-Z])PIN(?:[^A-Z]|$)", re.I)
# a value that may carry a secret whatever its name: an address with anything
# past its host (a user or token before `@`, a path such as a webhook's, a
# query such as ?token=), or an option such as --password=x
SECRET_VALUE = re.compile(r"://[^/\s@]*@|://[^/\s?#]+[/?#]\S*[^/\s]"
                          r"|(?:^|[\s_-])(?:pass(?:word)?|passwd|secret|token|api[_-]?key)\s*[=:]\s*\S",
                          re.I)
# a value shaped like user:password, as in a label that holds a basic-auth pair
USER_PASS = re.compile(r"^[^\s:/@]+:(?!//)\S+$")
# a volume or folder name that the guide's copy commands take as one word, and
# that tar doesn't read as a remote host (a colon)
PLAIN_PATH = re.compile(r"[A-Za-z0-9._/@+-]+")
# what the stack file already sets for a role, so the earlier file's value
# isn't carried: the keys, and for some the value that the stack file uses
_ENV_SHARED = {"TZ"}
_ENV_ENGINE = {"PUID": "1000", "PGID": "1000", "DB_NAME": "librenms", "DB_USER": "librenms",
               "DB_TIMEOUT": "60", "REDIS_PORT": "6379", "REDIS_DB": "0"}
_ENV_ENGINE_HOSTS = {"DB_HOST": "db", "REDIS_HOST": "redis"}
_ENV_DISPATCHER = {"SIDECAR_DISPATCHER": "1", "DISPATCHER_NODE_ID": "dispatcher-1"}
_ENV_DB = {"MYSQL_DATABASE": "librenms", "MYSQL_USER": "librenms",
           "MYSQL_RANDOM_ROOT_PASSWORD": "yes", "MYSQL_PASSWORD": None}

# settings that the override carries as they are
_CARRIED = ("user", "labels", "logging", "dns", "dns_search", "extra_hosts", "hostname",
            "domainname", "init", "read_only", "tmpfs", "shm_size", "ulimits", "sysctls",
            "cap_add", "devices", "mem_limit", "memswap_limit", "mem_reservation", "cpus",
            "cpu_shares", "cpu_quota", "cpu_period", "cpuset", "pids_limit", "deploy")
_LIMITS = {"mem_limit", "memswap_limit", "mem_reservation", "cpus", "cpu_shares", "cpu_quota",
           "cpu_period", "cpuset", "pids_limit", "deploy"}
# keys the stack file covers, or that don't carry over
_COVERED = {"image", "command", "entrypoint", "environment", "volumes", "ports", "restart",
            "security_opt", "cap_drop", "networks", "depends_on", "stop_grace_period",
            "healthcheck", "expose", "links", "pull_policy", "build"}


@dataclass
class Report:
    layout: str = ""                 # "alone" or "stack"
    custom: list[str] = field(default_factory=list)
    project: str | None = None
    env: list[str] = field(default_factory=list)
    override: str = ""
    reuse: list[tuple[str, str]] = field(default_factory=list)   # (volume name, who mounts it)
    # where the engines keep their data: what the guide copies cold before
    # the move, and puts back if the move migrated LibreNMS
    engine_volumes: list[str] = field(default_factory=list)     # LibreNMS's
    engine_folders: list[str] = field(default_factory=list)
    ox_volumes: list[str] = field(default_factory=list)         # Oxidized's: copied, never put back
    ox_folders: list[str] = field(default_factory=list)
    changes: list[str] = field(default_factory=list)
    unmapped: list[str] = field(default_factory=list)
    blockers: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.blockers


class NotCompose(ValueError):
    """The input isn't `docker compose config --format json` output."""


def load(text: str) -> dict:
    try:
        config = json.loads(text)
    except ValueError:
        raise NotCompose(
            "the input isn't JSON. The image has no YAML parser, so give it what Compose "
            "resolved: docker compose -f FILE config --format json | ... patchbay stack "
            "check -") from None
    if not isinstance(config, dict) or not isinstance(config.get("services"), dict) \
            or not config["services"]:
        raise NotCompose("the input has no services. It should be the output of "
                         "`docker compose -f FILE config --format json`")
    return config


# --- reading the services ----------------------------------------------------------------

def _image(svc: dict) -> tuple[str, str]:
    """(repository, tag) of a service's image; the tag is "" when there is none."""
    ref = str(svc.get("image") or "").split("@", 1)[0]
    last = ref.rsplit("/", 1)[-1]
    if ":" in last:
        repo, tag = ref.rsplit(":", 1)
        return repo, tag
    return ref, ""


def _command(svc: dict) -> list[str]:
    cmd = svc.get("command")
    if cmd is None:
        return []
    return [str(x) for x in cmd] if isinstance(cmd, list) else str(cmd).split()


def _env(svc: dict) -> dict[str, str]:
    env = svc.get("environment") or {}
    if isinstance(env, list):                       # Compose always gives a mapping; be kind
        env = dict(item.split("=", 1) if "=" in item else (item, "") for item in env)
    return {str(k): "" if v is None else str(v) for k, v in env.items()}


def _role(svc: dict) -> str | None:
    repo, _ = _image(svc)
    name = repo.rsplit("/", 1)[-1]
    if name == "patchbay":
        # `patchbay poller`, or the shell loop of earlier example files
        # (`while true; do patchbay poll; sleep ...; done`)
        polls = re.search(r"\bpoll(er)?\b", " ".join(_command(svc)))
        return "poller" if polls else "web"
    if name == "librenms":
        flag = _env(svc).get("SIDECAR_DISPATCHER", "").lower()
        return "dispatcher" if flag in ("1", "true", "yes") else "monitor"
    if name in ("mariadb", "mysql"):
        return "db"
    if name == "redis":
        return "cache"
    if name == "oxidized":
        return "oxidized"
    return None


def _env_files(svc: dict, base: str | None) -> tuple[list[str], bool, bool]:
    """(paths, some are optional, some can't be written down) of a service's
    `env_file:`. Some Compose versions keep the key in their output, and some
    fold the file's values into `environment` and drop it; the check handles
    both. It never opens the files: it carries the paths, so no value is read
    or printed."""
    raw = svc.get("env_file")
    if raw is None:
        return [], False, False
    items = raw if isinstance(raw, list) else [raw]
    paths: list[str] = []
    optional = odd = False
    for item in items:
        required = True
        if isinstance(item, dict):
            required = item.get("required", True) is not False
            item = item.get("path")
        if not isinstance(item, str) or not item or re.search(r"[\x00-\x1f]", item):
            odd = True
            continue
        optional = optional or not required
        paths.append(_path(item, base) if item.startswith("/") else item)
    return list(dict.fromkeys(paths)), optional, odd


_LISTEN_HOST = re.compile(r"[0-9A-Fa-f:.]{1,45}")


def _web_listen(svc: dict) -> tuple[str, str, bool]:
    """(host, port, other words) that a patchbay web command listens on, for
    a service on host networking. The command isn't copied: the override
    builds a new one from the two values, after it checks their form."""
    words = _command(svc)
    host, port, other = "0.0.0.0", "8080", False
    i = 0
    while i < len(words):
        word = words[i]
        key, eq, value = word.partition("=")
        if key in ("--host", "--port"):
            if not eq:
                i += 1
                value = words[i] if i < len(words) else ""
            if key == "--host" and _LISTEN_HOST.fullmatch(value):
                host = value
            elif key == "--port" and re.fullmatch(r"\d{1,5}", value) and 0 < int(value) < 65536:
                port = str(int(value))
            else:
                other = True
        elif word not in ("patchbay", "web") or i > 1:
            other = True
        i += 1
    return host, port, other


def _mounts(svc: dict) -> list[dict]:
    return [m for m in (svc.get("volumes") or []) if isinstance(m, dict)]


def _mount_at(svc: dict, target: str) -> dict | None:
    for m in _mounts(svc):
        if m.get("target") == target:
            return m
    return None


def _path(source: str, base: str | None) -> str:
    """A host folder as `.env` writes it: ./name when it sits under BASE, the
    folder that holds the compose file, and the absolute path otherwise."""
    if base:
        b = base.rstrip("/") or "/"
        if source == b:
            return "."
        if source.startswith(b + "/"):
            return "./" + source[len(b) + 1:]
    return source


def _scalar(value) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value)
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9_./-]*", text) and text.lower() not in {
            "true", "false", "yes", "no", "on", "off", "null", "y", "n"}:
        return text
    return json.dumps(text)


def _yaml(value, indent: int = 0) -> list[str]:
    """A small YAML writer for the override: mappings, lists, and scalars."""
    pad = "  " * indent
    lines: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(item, (dict, list)) and item:
                lines.append(f"{pad}{_scalar(key)}:")
                lines += _yaml(item, indent + 1)
            elif isinstance(item, (dict, list)):
                lines.append(f"{pad}{_scalar(key)}: {'{}' if isinstance(item, dict) else '[]'}")
            else:
                lines.append(f"{pad}{_scalar(key)}: {_scalar(item)}")
    elif isinstance(value, list):
        for item in value:
            if isinstance(item, (dict, list)):
                inner = _yaml(item, indent + 1)
                lines.append(f"{pad}- {inner[0].lstrip()}")
                lines += inner[1:]
            else:
                lines.append(f"{pad}- {_scalar(item)}")
    return lines


def compose_name(folder: str) -> str:
    """The project name that Compose gives a folder: lower case, only
    letters, digits, `-`, and `_`, and no `-` or `_` in front."""
    return re.sub(r"[^a-z0-9_-]", "", folder.lower()).lstrip("_-")


def _release(tag: str) -> tuple[int, int, int] | None:
    m = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", tag)
    return (int(m[1]), int(m[2]), int(m[3])) if m else None


def _volume_name(config: dict, mount: dict) -> str | None:
    """The name of the volume that a mount uses: Compose's resolved name."""
    key = str(mount.get("source") or "")
    entry = (config.get("volumes") or {}).get(key) or {}
    if entry.get("name"):
        return str(entry["name"])
    project = config.get("name")
    return f"{project}_{key}" if project and key else None


# --- the check ---------------------------------------------------------------------------

def check(config: dict, base: str | None = None) -> Report:
    """What moving the install that CONFIG describes to the stack file needs.
    BASE is the host folder that holds the compose file, when the caller
    gives it: paths under it print as ./name."""
    r = Report(project=config.get("name") or None)
    roles: dict[str, tuple[str, dict]] = {}
    for name, svc in config["services"].items():
        svc = svc if isinstance(svc, dict) else {}
        role = _role(svc)
        if role is not None and role in roles:
            r.blockers.append(
                f"`{roles[role][0]}` and `{name}` both look like the {NEW_NAME[role]} service "
                f"(image {_image(svc)[0]}). The check can't tell which one is yours, and "
                f"guessing wrong would point the stack at the wrong data. Run the other one "
                f"from a compose file of its own, then check again.")
            continue
        if role is None:
            image = str(svc.get("image") or "")
            if image and (SECRET_VALUE.search(image) or "@" in image.split("/", 1)[0]):
                image = "an image whose name isn't printed"
            # a build context can be an address with a token in it: never printed
            what = image or ("built from source" if svc.get("build") else "no image")
            r.unmapped.append(
                f"Service `{name}` ({what}) isn't one of the stack file's. Run it from a "
                f"compose file of its own, or add it to compose.override.yaml.")
            continue
        roles[role] = (name, svc)

    if "web" not in roles or "poller" not in roles:
        missing = "the web service" if "web" not in roles else "the poller"
        r.blockers.append(
            f"No patchbay image runs {missing} in this file. The check reads "
            f"`image: ghcr.io/dsmorgan/patchbay`. A service that builds patchbay from "
            f"source isn't mapped: build the image yourself, tag it, and set "
            f"PATCHBAY_VERSION to the tag.")
    engines = [k for k in ("monitor", "dispatcher", "db", "cache", "oxidized") if k in roles]
    r.layout = "stack" if engines else "alone"
    if r.layout == "stack" and len(engines) < 5:
        gone = [NEW_NAME[k] for k in ("monitor", "dispatcher", "db", "cache", "oxidized")
                if k not in roles]
        r.blockers.append(
            f"The file runs part of the engine stack (no {', '.join(gone)}). The stack file "
            f"runs all five engine services or none. For an install that uses LibreNMS and "
            f"Oxidized of its own, move to compose.app.yaml with the services you run in "
            f"another file.")

    services: dict[str, dict] = {}      # the override: new service name -> keys
    top_volumes: dict[str, dict] = {}   # the override: volume key -> settings
    env_lines: list[str] = []
    env_extra: dict[str, dict[str, str]] = {}

    def keep(role: str, key: str, value) -> None:
        services.setdefault(NEW_NAME[role], {})[key] = value

    # tags
    web, poller = roles.get("web"), roles.get("poller")
    tags = {_image(s)[1] for _, s in (web, poller) if s} if web and poller else set()
    for role in ("web", "poller"):
        if role in roles:
            repo, _tag = _image(roles[role][1])
            if repo != "ghcr.io/dsmorgan/patchbay":
                r.unmapped.append(
                    f"`{roles[role][0]}` runs {repo}, not ghcr.io/dsmorgan/patchbay. Put "
                    f"`image: {roles[role][1].get('image')}` under `{NEW_NAME[role]}` in "
                    f"compose.override.yaml, or pull the image from ghcr.io.")
    if len(tags) > 1:
        r.unmapped.append(
            f"The web service and the poller run different tags ({', '.join(sorted(map(repr, tags)))}). "
            f"The stack file has one PATCHBAY_VERSION for both. The check uses the web "
            f"service's.")
    tag = _image(web[1])[1] if web else ""
    if tag in ("", "latest"):
        pass
    else:
        rel = _release(tag)
        minor = re.fullmatch(r"v?(\d+)\.(\d+)", tag)
        if minor and (int(minor[1]), int(minor[2])) < FIRST_RELEASE[:2]:
            rel = (int(minor[1]), int(minor[2]), 0)       # the minor's newest is still below
        if rel is not None and rel < FIRST_RELEASE:
            r.changes.append(
                f"patchbay moves from {tag} to the newest release. The stack file needs "
                f"0.36.0 or later (its `init` service), so a pin below it doesn't carry. The "
                f"first start takes the pre-upgrade backup before it migrates.")
        elif rel is not None or re.fullmatch(r"v?\d+(\.\d+)?", tag):
            env_lines.append(f"PATCHBAY_VERSION={tag}")
            if r.layout == "stack":
                env_lines.append(f"PATCHBAY_ENGINES={tag}")
            r.custom.append("pinned tag")
        else:
            env_lines.append(f"PATCHBAY_VERSION={tag}")
            r.unmapped.append(
                f"The tag `{tag}` isn't a release number. PATCHBAY_VERSION={tag} holds "
                f"patchbay there, but the engine images have no such tag: leave "
                f"PATCHBAY_ENGINES unset.")
            r.custom.append("pinned tag")

    # patchbay's data folder
    data_mounts = {role: _mount_at(roles[role][1], "/data") for role in ("web", "poller")
                   if role in roles}
    for role, m in data_mounts.items():
        if m is None:
            r.blockers.append(
                f"`{roles[role][0]}` has no mount at /data. patchbay.db and patchbay.key "
                f"would live inside the container, and `docker compose down` deletes them. "
                f"Find them (`docker compose exec {roles[role][0]} ls /data`), copy them "
                f"out with `docker compose cp`, and mount a folder before you move.")
    if all(data_mounts.get(k) for k in ("web", "poller")) and len(data_mounts) == 2:
        a, b = data_mounts["web"], data_mounts["poller"]
        if (a.get("type"), a.get("source")) != (b.get("type"), b.get("source")):
            r.blockers.append(
                "The web service and the poller mount different things at /data. The stack "
                "file gives both the same one, and a poller that writes to a database that "
                "the web service doesn't read is a split install. Settle which holds your "
                "data, and copy it into the other first.")
        elif a.get("type") == "bind":
            path = _path(str(a["source"]), base)
            env_lines.append(f"PATCHBAY_DATA={path}")
        elif a.get("type") == "volume":
            actual = _volume_name(config, a)
            if actual:
                # by name and external, even when the name is the stack file's
                # own: Compose then refuses to start rather than create an
                # empty volume, which would start patchbay on a new database
                top_volumes["data"] = {"name": actual, "external": True}
                r.reuse.append((actual, "patchbay, poller"))
                r.custom.append("named data volume")
            else:
                r.blockers.append("The /data volume's name isn't in the input. Run the "
                                  "`docker compose config` of the move's guide again.")
        else:
            r.blockers.append(f"/data is a {a.get('type')} mount, which doesn't keep data "
                              f"across `docker compose down`.")
    for role in ("web", "poller"):
        if role in roles:
            env_extra[role] = {k: v for k, v in _env(roles[role][1]).items()
                               if k not in _ENV_SHARED}
    if web and (tz := _env(web[1]).get("TZ")) and tz != "UTC":
        env_lines.append(f"TZ={tz}    # skip this line if .env already has it")

    # host networking: the move to patchbay alone carries it, and the stack
    # can't carry it, because its engines are on a network that the host can't see
    host_net = {role for role in ("web", "poller") if role in roles
                and roles[role][1].get("network_mode") == "host"}
    for role in sorted(host_net):
        if r.layout == "stack":
            r.blockers.append(
                f"`{roles[role][0]}` sets network_mode: host. The stack file's engines sit on "
                f"an internal network that a service on the host's network can't reach, and "
                f"the stack publishes none of their ports. Run patchbay on the stack's network, "
                f"or keep the engines in a file of their own and move to compose.app.yaml.")
        else:
            keep(role, "network_mode", "host")
            r.custom.append("host networking")
    if "web" in host_net and r.layout == "alone":
        host, port, other = _web_listen(roles["web"][1])
        if (host, port) != ("0.0.0.0", "8080"):
            keep("web", "command", ["patchbay", "web", "--host", host, "--port", port])
        if other:
            # fail closed: a listen address that the check can't carry would
            # become 0.0.0.0 on the host's network, which may widen it
            r.blockers.append(
                f"`{roles['web'][0]}` uses host networking, and its command has a word that "
                f"the check can't carry: it carries only `--host` as an IP address and "
                f"`--port` as a number, never the command itself. Carry the command into "
                f"compose.override.yaml by hand, then run the check on a copy of your old "
                f"file without it.")
        r.changes.append(
            f"patchbay listens on {host}:{port} on the host: the override sets "
            f"`network_mode: host`. The stack file's `ports:` and PATCHBAY_PORT don't apply, "
            f"and Docker ignores the published port.")
        if "poller" not in host_net:
            r.unmapped.append(
                f"`{roles['web'][0]}` uses host networking and `{roles['poller'][0]}` doesn't "
                f"(or isn't in the file). Check that the poller reaches your sources.")

    # the web service's port
    if web and "web" not in host_net:
        published = [p for p in (web[1].get("ports") or []) if isinstance(p, dict)]
        main = [p for p in published if int(p.get("target") or 0) == CONTAINER_PORT]
        if main:
            m = main[0]
            if not m.get("published"):
                r.unmapped.append(
                    f"`{web[0]}` publishes container port {CONTAINER_PORT} on a random host "
                    f"port. The stack file publishes {DEFAULT_PORT}; set PATCHBAY_PORT to the "
                    f"port that you want.")
            elif str(m["published"]) != DEFAULT_PORT:
                env_lines.append(f"PATCHBAY_PORT={m['published']}")
                r.custom.append("port")
            host = str(m.get("host_ip") or "")
            if host and host != "0.0.0.0":
                env_lines.append(f"PATCHBAY_BIND={host}")
                r.custom.append("bind address")
            others = [p for p in published if p is not m]
        else:
            others = published
            r.unmapped.append(
                f"`{web[0]}` doesn't publish container port {CONTAINER_PORT}. The stack file "
                f"publishes it as {DEFAULT_PORT}. Set PATCHBAY_PORT to the host port that "
                f"you want.")
        if others:
            keep("web", "ports", [{k: v for k, v in p.items() if k != "mode"} for p in others])
            r.unmapped.append(f"`{web[0]}` publishes {len(others)} more port(s). The override "
                              f"adds them to the stack file's.")
        if web[1].get("network_mode"):
            r.unmapped.append(
                f"`{web[0]}` sets network_mode: {web[1]['network_mode']}. The stack file "
                f"doesn't use it, and the move doesn't carry it.")

    # extra mounts and environment on the patchbay services
    for role in ("web", "poller"):
        if role not in roles:
            continue
        name, svc = roles[role]
        extras = _carry_env(r, name, env_extra.get(role, {}), services, NEW_NAME[role])
        if extras:
            r.custom.append("extra environment")

    # the engines
    if r.layout == "stack" and len(engines) == 5:
        _engines(r, config, roles, base, services, top_volumes, env_lines)

    # mounts that the stack file has no place for, on every service
    handled = {"web": {"/data"}, "poller": {"/data"}, "monitor": {"/data"},
               "dispatcher": {"/data"}, "db": {"/var/lib/mysql"}, "cache": set(),
               "oxidized": {ORACLE}}
    for role, (name, svc) in roles.items():
        for m in _mounts(svc):
            if m.get("target") in handled[role]:
                continue
            new = NEW_NAME[role]
            if m.get("type") == "bind":
                line = _mount_line(m, base)
            elif m.get("type") == "volume" and m.get("source"):
                actual = _volume_name(config, m)
                if actual is None:
                    r.blockers.append(f"The name of the volume `{m.get('source')}` ({name}, "
                                      f"{m.get('target')}) isn't in the input.")
                    continue
                key = f"old-{m['source']}"
                top_volumes[key] = {"name": actual, "external": True}
                line = f"{key}:{m['target']}" + (":ro" if m.get("read_only") else "")
                r.reuse.append((actual, name))
            else:
                r.blockers.append(
                    f"`{name}` has a {m.get('type')} mount at {m.get('target')} that the "
                    f"check can't write down. Whatever it holds isn't carried.")
                continue
            services.setdefault(new, {}).setdefault("volumes", []).append(line)
            r.custom.append(f"extra mount {m.get('target')}")
    # a command or entrypoint that differs from the stack file's
    for role, (name, svc) in roles.items():
        if role in ("web", "poller"):
            continue
        cmd, entry = svc.get("command"), svc.get("entrypoint")
        # Neither carried nor printed: a command can hold a secret in any form,
        # and an engine started without its command is a silent change. Only
        # the stock database command (every release's docker-compose.stack.yml
        # has it, and no other engine command) passes.
        stock = STOCK_DB_COMMAND if role == "db" else []
        for key, value in (("command", cmd), ("entrypoint", entry)):
            if value and not (key == "command" and _command(svc) == stock):
                r.blockers.append(
                    f"`{name}` sets a {key} of its own, which the check doesn't print or "
                    f"carry. Carry this service's {key} into compose.override.yaml by hand, "
                    f"under `{NEW_NAME[role]}`, with any secret in it as ${{NAME}} from "
                    f".env. Then run the check on a copy of your old file without it.")

    # the settings that don't need a name of their own
    for role, (name, svc) in roles.items():
        new = NEW_NAME[role]
        for key in _CARRIED:
            if svc.get(key) not in (None, [], {}, "", False):
                keep(role, key, _mask(r, name, svc[key]))
                if key in _LIMITS:
                    r.custom.append("limits")
        grace = svc.get("stop_grace_period")
        if grace and grace not in ("1m0s", "1m", "60s") and role in ("web", "poller"):
            keep(role, "stop_grace_period", grace)
        elif grace and role in ("monitor", "dispatcher", "db", "cache", "oxidized"):
            keep(role, "stop_grace_period", grace)
        if svc.get("network_mode") and role not in ("web", "poller"):
            r.unmapped.append(f"`{name}` sets network_mode: {svc['network_mode']}, which the "
                              f"move doesn't carry.")
        if svc.get("network_mode") and role == "poller" and "poller" not in host_net:
            r.unmapped.append(f"`{name}` sets network_mode: {svc['network_mode']}, which the "
                              f"move doesn't carry.")
        files, optional, odd = _env_files(svc, base)
        if files:
            keep(role, "env_file", files)
            r.custom.append("env_file")
            r.unmapped.append(
                f"`{name}` reads {', '.join(files)} as its env_file. The override gives `{new}` "
                f"the same file. The check doesn't open it, so it can't say what the file sets; "
                f"a variable that the stack file sets itself wins over the file's."
                + (" Compose 2.20.1 has no optional env_file: the file must exist." if optional else ""))
        if odd:
            r.blockers.append(f"`{name}` has an env_file whose path the check can't write down. "
                              f"Rename the file, or carry it into compose.override.yaml by hand.")
        if svc.get("container_name"):
            r.unmapped.append(f"`{name}` sets container_name: {svc['container_name']}. The "
                              f"stack file leaves container names to Compose.")
        nets = [n for n in (svc.get("networks") or {}) if n != "default"]
        if nets:
            r.unmapped.append(f"`{name}` joins the network(s) {', '.join(nets)}. The stack "
                              f"file has only its default network and the internal "
                              f"`engines` network.")
        if svc.get("healthcheck") and role in ("web", "poller"):
            r.changes.append(f"`{name}`'s own health check goes: the image checks its own "
                             f"health.")
        elif svc.get("healthcheck") and role != "db":
            r.unmapped.append(f"`{name}` has a health check of its own. The override can set "
                              f"one on `{new}`.")
        leftovers = sorted(k for k in svc
                           if k not in _COVERED and k not in _CARRIED
                           and k not in ("container_name", "network_mode", "env_file")
                           and svc[k] not in (None, [], {}, "", False))
        if leftovers:
            r.unmapped.append(f"`{name}` sets {', '.join(leftovers)}, which the move doesn't "
                              f"carry.")

    # The stack file has no project name of its own, so Compose names it for
    # the folder, and finds a volume that it doesn't name outright only under
    # that prefix. When the old project had another name (`-p`, a `name:` in
    # the file, COMPOSE_PROJECT_NAME), the .env carries it.
    # The project name also picks the containers that `docker compose -f OLD
    # down` stops: under another name it stops nothing, and the old install
    # keeps running on the data that the new one starts on. So the line goes
    # in whenever the folder's name differs, whatever the volumes.
    if r.project:
        here = compose_name(base.rstrip("/").rsplit("/", 1)[-1]) if base else None
        if here != r.project:
            env_lines.insert(0, f"COMPOSE_PROJECT_NAME={r.project}")
            r.changes.append(
                f"Your install runs as the Compose project `{r.project}`"
                + (f", not `{here}`, the name of this folder" if here else "")
                + ". COMPOSE_PROJECT_NAME in .env gives both files that name, so the old "
                  "file's `down` stops your containers, and the stack file finds your "
                  "volumes instead of creating empty ones.")

    # the lists the report prints
    users: dict[str, list[str]] = {}
    for volume, who in r.reuse:
        users.setdefault(volume, []).extend(w.strip() for w in who.split(","))
    r.reuse = [(v, ", ".join(dict.fromkeys(w))) for v, w in users.items()]
    r.env = list(dict.fromkeys(env_lines))
    r.custom = list(dict.fromkeys(r.custom))
    document: dict = {}
    if services:
        document["services"] = services
    if top_volumes:
        document["volumes"] = top_volumes
    r.override = "\n".join(_yaml(document)) + "\n" if document else ""
    _changes(r, roles)
    return r


def _mask(r: Report, name: str, value):
    """VALUE without the secrets in it: a value under a key that looks like a
    secret (a logging option, a label) becomes a required variable."""
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if isinstance(v, str) and (SECRET_NAME.search(str(k)) or SECRET_NAME.search(v)
                                       or SECRET_VALUE.search(v) or USER_PASS.search(v)):
                var = re.sub(r"[^A-Za-z0-9]", "_", str(k)).upper()
                out[k] = "${%s:?set %s in .env}" % (var, var)
                r.unmapped.append(f"`{name}` has {k}, which looks like a secret. The override "
                                  f"reads ${{{var}}} from .env: add `{var}=` with the value "
                                  f"from your old file.")
            else:
                out[k] = _mask(r, name, v)
        return out
    if isinstance(value, list):
        return [_mask(r, name, v) for v in value]
    if isinstance(value, str) and SECRET_VALUE.search(value):
        r.blockers.append(f"`{name}` has a setting whose value looks like it holds a secret. "
                          f"The check doesn't print it: move the secret into .env as a "
                          f"variable in your old file, then check again.")
        return "(not printed)"
    return value


def _mount_line(m: dict, base: str | None) -> str | None:
    if m.get("type") == "bind":
        src = _path(str(m.get("source")), base)
    elif m.get("type") == "volume" and m.get("source"):
        return None                               # a named volume needs a top-level entry
    else:
        return None
    suffix = ":ro" if m.get("read_only") else ""
    return f"{src}:{m.get('target')}{suffix}"


def _carry_env(r: Report, name: str, env: dict[str, str], services: dict, new: str) -> dict:
    """The environment of a service that the stack file doesn't set, for the
    override. A secret's value isn't printed: the override requires it from
    the .env."""
    out: dict[str, str] = {}
    for key, value in sorted(env.items()):
        if (SECRET_NAME.search(key) or SECRET_NAME.search(value) or SECRET_VALUE.search(value)
                or USER_PASS.search(value)):
            out[key] = "${%s:?set %s in .env}" % (key, key)
            r.unmapped.append(
                f"`{name}` sets {key}, which looks like a secret. The override reads "
                f"${{{key}}} from .env: add `{key}=` with the value from your old file.")
        else:
            out[key] = value
    if out:
        services.setdefault(new, {})["environment"] = out
    return out


def _engines(r: Report, config: dict, roles: dict, base: str | None,
             services: dict, top_volumes: dict, env_lines: list[str]) -> None:
    proj = r.project
    db_name, db = roles["db"]
    db_env = _env(db)
    pw = _env(roles["monitor"][1]).get("DB_PASSWORD", "")
    db_pw = db_env.get("MYSQL_PASSWORD") or db_env.get("MARIADB_PASSWORD") or ""
    if not db_pw:
        r.blockers.append(
            f"`{db_name}` has no MYSQL_PASSWORD"
            + (" in its environment (the password may be in its env_file, which the check "
               "doesn't open)" if db.get("env_file") else "")
            + f", so the check can't tell the password that "
            f"the monitoring database already uses. The stack file adopts MYSQL_PASSWORD "
            f"from .env once; without it, LibreNMS can't sign in to the database you "
            f"have. Put the database's password in .env as MYSQL_PASSWORD before you move.")
    elif pw and pw != db_pw:
        r.blockers.append(
            f"`{roles['monitor'][0]}`'s DB_PASSWORD and `{db_name}`'s MYSQL_PASSWORD differ. "
            f"The stack file gives both one password, taken from MYSQL_PASSWORD in .env. "
            f"Use the password that the database accepts.")
    repo, tag = _image(db)
    stock_repo = repo in ("mariadb", "library/mariadb", "docker.io/library/mariadb")
    if repo.rsplit("/", 1)[-1] == "mysql":
        r.blockers.append(
            f"`{db_name}` runs MySQL. The stack file runs MariaDB {DB_FAMILY}, which doesn't "
            f"open a MySQL data directory. Keep your database service: put "
            f"`image: {db.get('image')}` under `monitor-db` in compose.override.yaml.")
    elif not stock_repo:
        services.setdefault("monitor-db", {})["image"] = db.get("image")
        r.custom.append("database image")
        r.changes.append(
            f"`{db_name}` runs an image other than Docker Hub's mariadb. The override keeps "
            f"your image on `monitor-db`; check that it is MariaDB {DB_FAMILY} or the release "
            f"that your data directory was last opened with.")
    elif not (tag == DB_FAMILY or tag.startswith(DB_FAMILY + ".") or tag.startswith(DB_FAMILY + "-")
              or tag == "10"):
        services.setdefault("monitor-db", {})["image"] = db.get("image")
        r.custom.append("MariaDB tag")
        r.changes.append(
            f"`{db_name}` runs MariaDB `{tag or 'latest'}`, not {DB_FAMILY}. MariaDB can't "
            f"open a data directory that a newer release has upgraded. The override keeps "
            f"your image on `monitor-db`.")
    bad_env = [k for k in _env(db) if k.startswith(("MYSQL_", "MARIADB_")) and k not in _ENV_DB]
    if bad_env:
        r.unmapped.append(f"`{db_name}` sets {', '.join(sorted(bad_env))}. A database that "
                          f"already exists ignores these, and the move doesn't carry them.")
    for k, want in (("MYSQL_DATABASE", "librenms"), ("MYSQL_USER", "librenms")):
        if _env(db).get(k, want) != want:
            r.blockers.append(f"`{db_name}` has {k}={_env(db)[k]}. The stack file's engines "
                              f"use `librenms` for both the database and the user.")

    # the data volumes
    wants = [("monitor", "/data", "lnms_data"), ("dispatcher", "/data", "lnms_data"),
             ("db", "/var/lib/mysql", "dbdata")]
    seen: dict[str, tuple[str, str]] = {}
    for role, target, key in wants:
        name, svc = roles[role]
        m = _mount_at(svc, target)
        if m is None:
            r.blockers.append(
                f"`{name}` has no mount at {target}. Its data would live inside the "
                f"container, and `docker compose down` deletes it.")
            continue
        ident = (str(m.get("type")), str(m.get("source")))
        if key in seen and seen[key] != ident:
            r.blockers.append(f"`{roles['monitor'][0]}` and `{name}` mount different things "
                              f"at /data.")
            continue
        seen[key] = ident
        if m.get("type") == "volume":
            actual = _volume_name(config, m)
            if actual is None:
                r.blockers.append(f"The name of `{m.get('source')}` isn't in the input.")
                continue
            r.reuse.append((actual, name))
            if actual not in r.engine_volumes:
                r.engine_volumes.append(actual)
            if proj and actual != f"{proj}_{key}":
                top_volumes[key] = {"name": actual, "external": True}
                r.custom.append(f"volume {actual}")
        elif m.get("type") == "bind":
            folder = _path(str(m['source']), base)
            services.setdefault(NEW_NAME[role], {}).setdefault("volumes", []).append(
                f"{folder}:{target}")
            if folder not in r.engine_folders:
                r.engine_folders.append(folder)
            r.custom.append(f"folder for {NEW_NAME[role]}")
        else:
            r.blockers.append(f"`{name}` keeps {target} in a {m.get('type')} mount, which "
                              f"doesn't survive `docker compose down`.")
    # the LibreNMS settings
    for role in ("monitor", "dispatcher"):
        name, svc = roles[role]
        env = _env(svc)
        for key, want in _ENV_ENGINE_HOSTS.items():
            if env.get(key, want) != want:
                r.blockers.append(
                    f"`{name}` sets {key}={env[key]}: it uses a {'database' if key == 'DB_HOST' else 'cache'} "
                    f"outside this file, and the stack file's engines use their own.")
        for key, want in {**_ENV_ENGINE, **(_ENV_DISPATCHER if role == "dispatcher" else {})}.items():
            have = env.get(key)
            if have is not None and have != want and key in ("DB_NAME", "DB_USER"):
                r.blockers.append(f"`{name}` sets {key}={have}. The stack file's engines use "
                                  f"{want}.")
        skip = set(_ENV_SHARED) | set(_ENV_ENGINE) | set(_ENV_ENGINE_HOSTS) | {"DB_PASSWORD"}
        if role == "dispatcher":
            skip |= set(_ENV_DISPATCHER)
        carry = {k: v for k, v in env.items() if k not in skip}
        # a default the earlier file changed: carried, except the cache's port,
        # which the stack file's cache doesn't listen on
        defaults = {**_ENV_ENGINE, **(_ENV_DISPATCHER if role == "dispatcher" else {})}
        for key in ("PUID", "PGID", "DB_TIMEOUT", "REDIS_DB", "DISPATCHER_NODE_ID"):
            if key in defaults and env.get(key) not in (None, defaults[key]):
                carry[key] = env[key]
        if env.get("REDIS_PORT") not in (None, "6379"):
            r.changes.append(f"`{name}` sets REDIS_PORT={env['REDIS_PORT']}. The stack file's "
                             f"cache listens on 6379, and LibreNMS connects there.")
        if carry:
            _carry_env(r, name, carry, services, NEW_NAME[role])
            r.custom.append("extra environment")
    # Oxidized's folder
    name, ox = roles["oxidized"]
    m = _mount_at(ox, ORACLE)
    if m is None:
        r.blockers.append(
            f"`{name}` has no mount at {ORACLE}. Its config, device list, and the git "
            f"history of every device config would live inside the container, and "
            f"`docker compose down` deletes them. Copy them out first.")
    elif m.get("type") == "bind":
        folder = _path(str(m['source']), base)
        env_lines.append(f"PATCHBAY_CONFIGS={folder}")
        r.ox_folders.append(folder)
    elif m.get("type") == "volume":
        actual = _volume_name(config, m)
        if actual and not (proj and actual == f"{proj}_configs"):
            top_volumes["configs"] = {"name": actual, "external": True}
            r.custom.append("named config volume")
        if actual:
            r.reuse.append((actual, name))
            r.ox_volumes.append(actual)
    for role in ("monitor", "oxidized"):
        name, svc = roles[role]
        for p in svc.get("ports") or []:
            if isinstance(p, dict) and p.get("published"):
                host = f"{p['host_ip']}:" if p.get("host_ip") else ""
                r.changes.append(f"`{name}` stops publishing {host}{p['published']}. "
                                 f"patchbay reaches it as {'librenms:8000' if role == 'monitor' else 'oxidized:8888'} "
                                 f"on the Compose network.")
    for role in ("db", "cache", "oxidized"):
        name, svc = roles[role]
        extra = {k: v for k, v in _env(svc).items() if k not in _ENV_SHARED
                 and not k.startswith(("MYSQL_", "MARIADB_"))}
        if extra:
            _carry_env(r, name, extra, services, NEW_NAME[role])
            r.custom.append("extra environment")
    odd = [n for n in r.engine_volumes + r.engine_folders + r.ox_volumes + r.ox_folders
           if not PLAIN_PATH.fullmatch(n)]
    if odd:
        r.blockers.append(
            f"{len(odd)} of the engines' volumes or folders have a space, a quote, a colon, or "
            f"another character in their name that the guide's copy commands don't take as "
            f"one word. Copy those by hand while the stack is down, or rename them first.")
    # the guide writes its copies into the compose folder: a data folder that
    # holds it would copy (and on the way back, delete) the copies themselves
    here = (base or "").rstrip("/") + "/"
    if any(f in (".", "./", "..") or f.startswith("../")
           or (base and f.startswith("/") and here.startswith(f.rstrip("/") + "/"))
           for f in r.engine_folders + r.ox_folders):
        r.blockers.append(
            "An engine keeps its data in the compose file's folder or a folder above it. The "
            "guide writes its copies there, so the copy would hold itself. Move the data into "
            "a folder of its own first.")
    for role in ("db", "cache"):
        name, svc = roles[role]
        if svc.get("ports"):
            r.changes.append(f"`{name}` stops publishing its port: it sits on an internal "
                             f"network with no route in or out.")


def _changes(r: Report, roles: dict) -> None:
    renames = [f"`{roles[k][0]}` becomes `{NEW_NAME[k]}`" for k in roles
               if roles[k][0] != NEW_NAME[k]]
    if renames:
        r.changes.insert(0, "Service names change: " + ", ".join(renames) + ". Scripts that "
                         "name a service need the new name."
                         + (" `librenms` and `oxidized` still resolve on the network, so "
                            "saved addresses keep working." if r.layout == "stack" else ""))
    if r.layout == "stack":
        r.changes.append("LibreNMS and Oxidized run from patchbay-monitor and "
                         "patchbay-config-backup, which carry the engine versions that CI "
                         "tested with the release. The first start pulls them. Compare "
                         "your LibreNMS version with the one in patchbay-monitor before you "
                         "move (the guide shows how).")
        r.changes.append("New volumes: requests, link, engine-secrets, share. The "
                         "monitoring database's password goes into engine-secrets, taken "
                         "from MYSQL_PASSWORD in .env (kept in .env until you're sure you "
                         "won't go back).")
    else:
        r.changes.append("A new volume, share, is mounted at /share. Nothing else changes "
                         "for patchbay alone.")
    r.changes.append("`PATCHBAY_STACK` tells the image it runs from the stack file. Your "
                     "database keeps its sign-in mode, including none, and data/.env is "
                     "still read.")


# --- printing ----------------------------------------------------------------------------

LAYOUTS = {"alone": "patchbay alone (docker-compose.example.yml)",
           "stack": "the public stack (docker-compose.stack.yml)"}


def render(r: Report) -> str:
    out = []
    kind = LAYOUTS[r.layout]
    if r.custom:
        kind += ", customized: " + ", ".join(r.custom)
    out.append(f"Layout: {kind}")
    out.append(f"Compose project: {r.project or '(not in the input)'}")
    out.append("")
    out.append("Add to .env:" if r.env else "Add to .env: nothing")
    out += [f"  {line}" for line in r.env]
    if r.layout == "stack":
        out.append("  Make sure .env has MYSQL_PASSWORD=<the monitoring database's password>: the "
                   "database already uses it, and the check can't see .env.")
    if r.override:
        out += ["", "Save as compose.override.yaml:", ""]
        out += [f"  {line}" for line in r.override.rstrip("\n").split("\n")]
    if r.reuse:
        out += ["", "The move must reuse these volumes. `docker volume ls` lists each, and the "
                    "new file names them the same way when you run it from the same directory "
                    "with the .env lines above:"]
        out += [f"  {name}    (now used by {who})" for name, who in r.reuse]
    lists = (r.engine_volumes, r.engine_folders, r.ox_volumes, r.ox_folders)
    # a name that the shell would split or run is never printed in the line
    if any(lists) and all(PLAIN_PATH.fullmatch(n) for names in lists for n in names):
        out += ["", "Copy these cold before the move (layout 2 of the guide pastes this line). "
                    "VOLS and FOLDERS hold LibreNMS's data, which the way back puts back; "
                    "OX_VOLS and OX_FOLDERS hold Oxidized's, which it keeps:"]
        out.append("  " + " ".join(f"{var}='{' '.join(names)}'" for var, names
                                   in zip(("VOLS", "FOLDERS", "OX_VOLS", "OX_FOLDERS"), lists)))
    out += ["", "What changes:"] + [f"  - {c}" for c in r.changes]
    if r.unmapped:
        out += ["", "What the check can't map (decide each):"] + [f"  - {u}" for u in r.unmapped]
    out.append("")
    if r.blockers:
        out.append("Stop. Fix these before you move:")
        out += [f"  - {b}" for b in r.blockers]
    else:
        out.append("No blockers.")
    return "\n".join(out) + "\n"
