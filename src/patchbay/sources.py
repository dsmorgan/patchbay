"""The built-in data sources as settings (ADR-0005 rules 4 and 5): what each
one needs, how the env file spells it, and who may change it.

A source has an *entry*, which anyone who can open Settings may see: its
address and its certificate check. Beside it, encrypted, is its *credential*:
a dict of every part that signs patchbay in, user names included. A login in
an address (`http://user:password@oxidized:8888`) is a credential too, so it
never stays in the entry.

The env file owns the sources until the database takes them over
(settings_store.change), and from then on only the database does.

A plugin that declares settings (plugin_settings.py, #644) is a source under
the same rules. Its entry is in a list of its own, `plugins`: it was never in
the env file, so the database owns it from the start. Its credential is a dict
of the secrets that it declares. What decides where a credential may go is
here for both: `place`, `target`, and `exposes`. A plugin that declares
nothing reads its own environment variables.
"""

from __future__ import annotations

import base64
import contextlib
import json
import os
import re
import ssl
import string
import stat
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping
from urllib.parse import quote, quote_plus, unquote

import httpx

from .redact import hide_userinfo

TRUE, FALSE = ("1", "true", "on", "yes"), ("0", "false", "off", "no")
OVERRIDE = "PATCHBAY_OPEN_SOURCE_EDITING"

LOGIN = "login"     # the part of a credential that an address can carry


@dataclass(frozen=True)
class Source:
    """One built-in source. `address` is the field of config.Settings that
    holds its address, and `parts` maps each part of its credential to the
    field that holds it. `vars` gives each field's environment variables, the
    current name first. `extra` are the fields that have none: a new setting of
    a source gets no variable (ADR-0005), so only the database sets it, and it
    may be empty. A statistics backend's source may also carry its UI words, so
    its module holds them instead of the core."""
    title: str
    address: str
    parts: dict[str, str]
    vars: dict[str, tuple[str, ...]]
    extra: tuple[str, ...] = ()
    part_labels: dict[str, tuple[str, bool]] = field(default_factory=dict)
    example: str = ""
    hint: str = ""
    search: str = ""
    url: bool | None = None


SOURCES: dict[str, Source] = {
    "librenms": Source("LibreNMS", "librenms_url", {"token": "librenms_token"},
                       {"librenms_url": ("LIBRENMS_URL",), "librenms_token": ("LIBRENMS_TOKEN",)}),
    "oxidized": Source("Oxidized", "oxidized_url", {}, {"oxidized_url": ("OXIDIZED_URL",)}),
    "phpipam": Source("phpIPAM", "ipam_url", {"token": "ipam_token"},
                      {"ipam_url": ("IPAM_URL",), "ipam_app_id": ("IPAM_APP_ID",),
                       "ipam_token": ("IPAM_TOKEN",)}),
    "unifi": Source("UniFi", "unifi_url", {"user": "unifi_user", "password": "unifi_pass"},
                    {"unifi_url": ("UNIFI_URL",), "unifi_user": ("UNIFI_USER",),
                     "unifi_pass": ("UNIFI_PASS",)}, extra=("unifi_site",)),
    "opnsense": Source("OPNsense", "opnsense_host",
                       {"key": "opnsense_api_key", "secret": "opnsense_api_secret"},
                       {"opnsense_host": ("OPNSENSE_HOST",),
                        "opnsense_api_key": ("OPNSENSE_API_KEY",),
                        "opnsense_api_secret": ("OPNSENSE_API_SECRET",)}),
    "pfsense": Source("pfSense", "pfsense_host", {"key": "pfsense_api_key"},
                      # the older name, from the first round of pfSense support
                      {"pfsense_host": ("PFSENSE_HOST",),
                       "pfsense_api_key": ("PFSENSE_API_KEY", "PFSENSE_API_SECRET")}),
    "vsphere": Source("vSphere", "vsphere_host", {"user": "vsphere_user", "password": "vsphere_pass"},
                      {"vsphere_host": ("VSPHERE_HOST",), "vsphere_user": ("VSPHERE_USER",),
                       "vsphere_pass": ("VSPHERE_PASS",)}),
}


VERIFY_VARS = {"vsphere": "VSPHERE_TLS_VERIFY"}


# --- a plugin that declares settings (#644) --------------------------------------

def plugin_fields(name: str) -> tuple | None:
    """The fields that an installed plugin declares, () for one that declares
    none, and None for a plugin that isn't installed or didn't load."""
    from .collectors import declared        # it imports config, which imports this

    return None if name in SOURCES else declared(name)


def plugin_secrets(name: str) -> tuple[str, ...]:
    from .plugin_settings import secret_names

    return secret_names(plugin_fields(name) or ())


def title(name: str) -> str:
    """What the pages and the history call a source."""
    if name in SOURCES:
        return SOURCES[name].title
    from .collectors import all_collectors
    from .source_kinds import title_of

    return title_of(all_collectors().get(name)) or name


# --- who may change a source ----------------------------------------------------

def signed_in(env: Mapping[str, str]) -> bool:
    """Whether the UI asks people to sign in. A mode patchbay doesn't know
    isn't one that does."""
    return (env.get("PATCHBAY_AUTH") or "").strip().lower() in ("password", "oidc")


def open_to_all(env: Mapping[str, str]) -> bool:
    """Whether anyone who can open the UI may edit sources: the override is
    on, and nobody signs in."""
    return not signed_in(env) and (env.get(OVERRIDE) or "").strip().lower() in TRUE


def editable(env: Mapping[str, str]) -> bool:
    """Rule 4: editing a source in the UI takes sign-in, or the override."""
    return signed_in(env) or open_to_all(env)


# --- an entry's fields ------------------------------------------------------------
# As in settings_store: the value to store, or ValueError with the rest of a
# sentence that starts with the field's name. These accept whatever the env
# file had in effect; source_view is stricter with what someone types.

def check_source(v: Any) -> str:
    if not isinstance(v, str) or v not in SOURCES:
        raise ValueError(f"must be one of {', '.join(SOURCES)}")
    return v


def check_address(v: Any) -> str:
    if not isinstance(v, str) or not v.strip():
        raise ValueError("must be text in quotes")
    if "@" in v:
        raise ValueError("can't hold a user name or password")
    if "?" in v or "#" in v:        # could carry a token, and no source takes one there
        raise ValueError("can't have a ? or # in it")
    if "\\" in v or not v.isprintable():      # programs disagree on where a \ ends the host
        raise ValueError("has a character in it that an address can't have")
    return v


def typed_address(text: str, example: str, scheme: bool | None) -> str:
    """An address that someone typed, or ValueError with a sentence. `scheme`:
    whether it starts with http:// or https://, None if it may."""
    such = f"such as {example}"
    if scheme and not re.match("https?://", text):
        raise ValueError(f"Start with http:// or https://, {such}.")
    if "://" in text and scheme is False:
        raise ValueError(f"Enter only the name, {such}.")
    try:
        parsed = httpx.URL(text if "://" in text else f"https://{text}")
        check_address(text)
    except httpx.InvalidURL:
        raise ValueError(f"Enter an address, {such}.") from None
    except ValueError as e:
        raise ValueError(f"This {e}.") from None
    if parsed.scheme not in ("http", "https") or not parsed.host or re.search(r"[\s\\]", text):
        raise ValueError(f"Enter an address, {such}.")
    if "://" not in text and parsed.path not in ("", "/"):
        raise ValueError(f"Enter only the name, {such}.")
    return text


def clean_login(name: str, login: str) -> str:
    """A login as a URL spells it, or ValueError. It goes back in front of the
    address to connect, so it must end where split_login says: the host of
    `http://a/@b` is a, not b. The rest is escaped the way httpx would."""
    if name == "vsphere" or re.search(r"[/?#\x00-\x1f\x7f]", login):
        raise ValueError("can't have that before the @")
    return quote(login, safe=":@%!$&()*+,;=~")       # UnicodeError is a ValueError


def check_app_id(v: Any) -> str:
    if not isinstance(v, str) or not v.strip() or not v.isprintable():
        raise ValueError("must be text in quotes")
    return v


def check_site(v: Any) -> str:
    """The ID of a UniFi site. It goes into the path of a request, so nothing
    that could change the path is one."""
    if not isinstance(v, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", v):
        raise ValueError("must be a site's ID: letters, digits, - and _")
    return v


def check_verify(v: Any) -> bool | str:
    if isinstance(v, bool) or (isinstance(v, str) and v.strip()
                               and not re.search(r"[\x00-\x1f\x7f]", v)):
        return v
    raise ValueError("must be true, false, or the path of a CA file in quotes")


def titles(names: Iterable[str]) -> str:
    *rest, last = [title(n) for n in names]
    return f"{', '.join(rest)}{',' * (len(rest) > 1)} and {last}" if rest else last


class BadCA(OSError):
    """A source's CA file can't be used. Always the same words: whoever may
    edit a source must not learn which files the host has."""

    def __init__(self) -> None:
        super().__init__("patchbay can't use the CA file of this source")


CA_MAX = 5_000_000      # a bundle of every public CA is a few hundred kilobytes


def ca_context(path: str) -> ssl.SSLContext:
    """A check against the CA file that someone entered for a source. Only a
    regular file of a sane size: opening a FIFO or a device could block."""
    try:
        if not stat.S_ISREG(os.stat(path).st_mode):
            raise BadCA
        with open(os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)), "rb") as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                raise BadCA
            data = f.read(CA_MAX + 1)
        if len(data) > CA_MAX:
            raise BadCA
        # only base64 in between: `.*?` would read the rest of the file again
        # for each BEGIN without an END, and hold up every thread meanwhile
        return ssl.create_default_context(cadata="\n".join(re.findall(
            "-----BEGIN (?:TRUSTED |X509 )?CERTIFICATE-----[A-Za-z0-9+/=\\s]*+"
            "-----END (?:TRUSTED |X509 )?CERTIFICATE-----", data.decode("latin-1"))) or "none")
    except (OSError, ValueError):
        raise BadCA from None


# --- the env file -------------------------------------------------------------------

def parse_verify(raw: str) -> bool | str:
    if raw in ("1", "true", "yes"):
        return True
    if raw in ("0", "false", "no"):
        return False
    return raw      # a CA file's path


def env_fields(env: Mapping[str, str]) -> dict[str, str | None]:
    """The fields of Settings as the env file sets them."""
    return {field: next((env[v] for v in s.vars.get(field, ()) if env.get(v)), None)
            for s in SOURCES.values() for field in (*s.vars, *s.extra)}


def env_verify(env: Mapping[str, str], name: str) -> bool | str | None:
    """A source's own certificate check, None for the default."""
    raw = env.get(VERIFY_VARS.get(name, "")) or ""
    return parse_verify(raw) if raw else None


_SCHEME = r"((?:[A-Za-z][A-Za-z0-9+.-]*://)?)"


def split_login(address: str) -> tuple[str, str | None]:
    """An address without its `user:password@`, and that login. It ends at
    the last @, as hide_userinfo reads it, so no part of a password with an
    @ or a slash in it stays behind."""
    m = re.fullmatch(_SCHEME + "(.*)@(.*)", address, re.S)
    return (m[1] + m[3], m[2]) if m else (address, None)


def join_login(address: str, login: str | None) -> str:
    """What split_login took apart."""
    scheme = re.match(_SCHEME, address)[1]
    return address if login is None else f"{scheme}{login}@{address[len(scheme):]}"


def env_credential(env: Mapping[str, str], name: str) -> dict[str, str]:
    """The parts of a source's credential that the environment has, or
    ValueError if its address has a login that can't be one."""
    s, fields = SOURCES[name], env_fields(env)
    out = {part: fields[f] for part, f in s.parts.items() if fields[f]}
    login = split_login(fields[s.address] or "")[1]
    return {**out, LOGIN: clean_login(name, login)} if login is not None else out


def from_env(env: Mapping[str, str]) -> tuple[list[dict], dict[str, dict], dict[str, str]]:
    """The sources the env file sets: the entries, the credential of each, and
    for each source that can't become an entry, why. A source without an
    address was never in use. No line repeats a value."""
    entries: list[dict] = []
    credentials: dict[str, dict] = {}
    problems: dict[str, str] = {}
    for name, s in SOURCES.items():
        raw = env_fields(env)[s.address]
        if not raw:
            continue
        entry: dict[str, Any] = {"source": name, "address": split_login(raw)[0]}
        app_id, verify = env_fields(env).get("ipam_app_id"), env_verify(env, name)
        if name == "phpipam" and app_id:
            entry["app_id"] = app_id
        if verify is not None:
            entry["verify_certificate"] = verify
        var, what = s.vars[s.address][0], "an address"
        try:
            check_address(entry["address"])
            credential = env_credential(env, name)
            if "app_id" in entry:
                var, what = s.vars["ipam_app_id"][0], "it"
                check_app_id(entry["app_id"])
            if verify is not None:
                var, what = VERIFY_VARS[name], "it"
                check_verify(verify)
        except ValueError as e:
            # the checks' own words for these two are about a settings file
            why = ("has a character that patchbay can't use" if isinstance(e, UnicodeError) else
                   "is blank, or has a character that patchbay can't use"
                   if var in ("IPAM_APP_ID", VERIFY_VARS.get(name)) else e)
            problems[name] = f"{var}: not imported, because {what} {why}"
            continue
        entries.append(entry)
        credentials[name] = credential
    return entries, credentials, problems


def credentials_for(env: Mapping[str, str], entries: list[dict]) -> dict[str, dict]:
    """The environment's credentials for a settings file's sources. One that
    comes with another address than the file's belongs to another server, such
    as the old one in a line nobody removed, so it isn't used."""
    out = {}
    for e in entries:
        s = SOURCES[e["source"]]
        theirs = split_login(env_fields(env)[s.address] or "")[0]
        try:
            found = env_credential(env, e["source"])
        except ValueError:      # not a login, so the address isn't this one either
            continue
        if found and (not theirs or theirs.rstrip("/") == e["address"].rstrip("/")):
            out[e["source"]] = found
    return out


# --- an entry and its credential ------------------------------------------------------

def place(entry: Mapping[str, Any]) -> list[Any]:
    """Where a source's credential goes. For a plugin, that is every setting
    but its secrets, whatever their type: patchbay can't tell which of them
    the plugin connects with. A text can be a host name, and a switch can turn
    off encryption. A UniFi site isn't part of it: it only says what to read
    from the server that the credential already goes to."""
    if "settings" in entry:
        return ["plugin", entry["source"], entry["settings"]]
    return [entry["source"], entry["address"], entry.get("app_id")]


def target(entry: Mapping[str, Any]) -> list[Any]:
    """What a source's credential is encrypted for: where it goes, and how
    patchbay checks that it's the right server."""
    return [*place(entry), entry.get("verify_certificate")]


def exposes(old: Mapping[str, Any], new: Mapping[str, Any]) -> bool:
    """Rule 5: whether a change could hand the saved credential to another
    server, so it has to be entered again. Any change to `place` counts.
    So does any change to the certificate check, except turning it on, or
    changing it when it was off. Only the stored values matter here: what the
    default is can differ between the two services."""
    was, now = old.get("verify_certificate"), new.get("verify_certificate")
    return place(old) != place(new) or (was != now and now is not True and was is not False)


def missing_parts(name: str, credential: Mapping[str, str] | None) -> list[str]:
    if name not in SOURCES:
        secrets = plugin_secrets(name)
        return [f.name for f in plugin_fields(name) or () if f.name in secrets
                and f.required and not (credential or {}).get(f.name)]
    return [p for p in SOURCES[name].parts if not (credential or {}).get(p)]


def complete(name: str, fields: Mapping[str, str | None]) -> bool:
    """Whether a source has all it needs to be polled."""
    return all(fields.get(f) for f in SOURCES[name].vars)


def fields(entry: Mapping[str, Any], credential: Mapping[str, str]) -> dict[str, str | None]:
    """A source's fields of Settings."""
    s = SOURCES[entry["source"]]
    out = {s.address: join_login(entry["address"], credential.get(LOGIN)),
           **{f: credential.get(part) for part, f in s.parts.items()}}
    if "unifi_site" in s.extra:
        out["unifi_site"] = entry.get("site")
    return {**out, "ipam_app_id": entry.get("app_id")} if "ipam_app_id" in s.vars else out


def plugin_secret_values(settings: Any, name: str | None = None) -> set[str]:
    """The secrets of a plugin, or of every one, by what it declares and not by
    what a setting is called. With every one come those of the plugins that
    aren't in use (Settings.idle_secrets)."""
    have = vars(settings)
    out = {v for n, mine in (have.get("plugins") or {}).items() if name in (None, n)
           for f in mine.secrets if isinstance(v := mine.values.get(f), str)}
    return out | set((have.get("idle_secrets") or ()) if name is None else ())


def _quoted(forms: Iterable[str]) -> set[str]:
    """Each form as it is, and as Python and JSON quote it. Python escapes a '
    only if the whole text has a " too, so `'"` before the form asks for that.
    PHP's JSON escapes a slash."""
    return {q for f in forms for b in (f.encode(errors="surrogateescape"),)
            for j in (json.dumps(f)[1:-1], json.dumps(f, ensure_ascii=False)[1:-1])
            for q in (f, j, j.replace("/", "\\/"), repr(f)[1:-1], repr("'\"" + f)[4:-1],
                      repr(b)[2:-1], repr(b"'\"" + b)[5:-1])}


def _spelled(secret: str) -> set[str]:
    """The ways that a secret turns up in a text: as it is, as a URL spells it,
    and each of those quoted once or twice, as when an error has the repr of a
    JSON body. httpx keeps more characters
    in a path than in a query, and it says which itself."""
    forms = {secret, secret.strip(), unquote(secret)}
    for v in (secret, secret.strip()):
        forms |= {q(v, safe=safe, errors="surrogateescape") for q in (quote, quote_plus)
                  for safe in ("", "/")}
        for before in ("https://h.example.net/", "https://h.example.net/?v="):
            with contextlib.suppress(httpx.InvalidURL, ValueError):
                forms.add(str(httpx.URL(before + v)).removeprefix(before))
    forms |= {re.sub("%[0-9A-F]{2}", lambda m: m[0].lower(), f) for f in forms}
    return _quoted(_quoted(forms))


_BASE64 = frozenset(string.ascii_letters + string.digits + "+/-_=")


def _in_base64(secret: str) -> set[str]:
    """What base64 makes of a secret after any user name: it depends only on
    how many bytes come before it, modulo 3. The first and last characters mix
    in what is beside the secret, so they are left out. Empty for a secret of
    fewer than 5 bytes: what is left could be part of a word."""
    raw, out = secret.encode(errors="surrogateescape"), set()
    if len(raw) < 5:
        return out
    for before in range(3):
        first, last = -(-before * 8 // 6), (before + len(raw)) * 8 // 6
        for encode in (base64.b64encode, base64.urlsafe_b64encode):
            out.add(encode(b"\0" * before + raw).decode()[first:last])
    return out


def cover(text: str, secrets: Iterable[str], mark: str, least: int) -> str:
    """`text` with `mark` in place of each secret of at least that many
    characters, however it is spelled (`_spelled`), and in place of any base64
    with one in it, such as a Basic header. The one way to hide a known secret
    in a text."""
    return coverer(secrets, mark, least)(text)


def coverer(secrets: Iterable[str], mark: str, least: int) -> Callable[[str], str]:
    """`cover` for many texts."""
    secrets = {s for s in secrets if len(s) >= least}
    forms = sorted((f for f in set().union(*map(_spelled, secrets)) if len(f) >= least),
                   key=len, reverse=True)
    cores = set().union(*map(_in_base64, secrets))

    def do(text: str) -> str:
        for core in cores:
            done, at = [], 0
            while (i := text.find(core, at)) >= 0:
                start, end = i, i + len(core)
                while start > at and text[start - 1] in _BASE64:
                    start -= 1
                while end < len(text) and text[end] in _BASE64:
                    end += 1
                done += [text[at:start], mark]
                at = end
            text = "".join(done) + text[at:]
        for f in forms:
            text = text.replace(f, mark)
        return text
    return do


def mask(text: str, settings: Any, name: str) -> str:
    return masker(settings, name)(text)


def masker(settings: Any, name: str) -> Callable[[str], str]:
    """A function that takes the credential of the source called `name` out of
    a text. Only that source's: the server can choose the text, and masking another one's
    password in it would confirm a guess. Never raises. `settings` is a
    config.Settings."""
    s, have = SOURCES.get(name), vars(settings)
    if s:
        login = split_login(have.get(s.address) or "")[1] or ""
        password = login.partition(":")[2]
        secrets = {login, password, *re.split("[/?#@:]", password),     # of a bad address
                   *(have.get(f) or "" for part, f in s.parts.items() if part != "user")}
    else:
        secrets = plugin_secret_values(settings, name)
    return coverer(secrets, "•••", 3)


def hide(text: str, settings: Any, name: str) -> str:
    """`text`, from a source called `name` or about it, without its
    credential (`mask`), or a login in any URL: a request that fails can quote
    the header or the address it was sent with."""
    return hide_userinfo(mask(text, settings, name)) or ""


# --- statistics backends' own sources (#stats) --------------------------------

def _register_backend_sources() -> None:
    """Add each statistics backend's declared data source to SOURCES."""
    from . import stats

    for backend in stats.BACKENDS.values():
        spec = backend.source
        if spec is None or backend.name in SOURCES:
            continue
        SOURCES[backend.name] = Source(
            spec.title, spec.address, dict(spec.parts), dict(spec.vars),
            part_labels=dict(spec.part_labels), example=spec.example,
            hint=spec.hint, search=spec.search, url=spec.url)


_register_backend_sources()
# every variable that sets a built-in source, and the source it sets
VARS = {var: name for name, s in SOURCES.items() for names in s.vars.values() for var in names}
VARS |= {var: name for name, var in VERIFY_VARS.items()}
# the fields of Settings that sources fill
FIELDS = tuple(field for s in SOURCES.values() for field in (*s.vars, *s.extra))
