"""The stored form of a config that a collector hands to db.save_config (#643).

A document is structured data: a dict or a list. Each secret in it becomes a
keyed stamp of itself (redact.stamp), so a changed secret still shows as a
change and its value is never stored. What counts as one:

- everything below a secret's name (_SECRET_NAME_RE, which redact_xml uses too),
  keys as well as values;
- everything beside a name, as in `{"name": "password", "value": "..."}` or
  `["password", "..."]`;
- any other string, a key or a value, that names a secret, whole: `pin 4711`
  doesn't say which part is the secret;
- in a string that names none, the logins and tokens in its URLs. If it holds
  anything else that a line of a config would lose (snapshot.scrub_config), the
  whole string.

Text isn't a document. It has too many forms to parse, and each one that a
parser gets wrong is a secret on disk.

When in doubt, a rule hides. The cost is a line that reads as a stamp. What stays
readable although it names a secret is a short list: _NAMES, _BEFORE, _AFTER,
_SETTINGS, a firewall rule's `"type": "pass"`, a list's items before the name, the
other sections of a config (_Rules.said), and what is empty, None, True, or False.
The rules are safe to apply twice: a stamp stays as it is.

OPNsense's config.xml doesn't come through here, only through redact_xml. More
rules would give each stored revision another hash, and every install one false
change. tests/test_redact.py pins every rule that this module reaches to
redact.REDACTION_VERSION.
"""

from __future__ import annotations

import json
import math
import re
import unicodedata
from collections.abc import Iterable, Mapping
from typing import Any

from .redact import _ALREADY, _SECRET_NAME_RE, _is_secret, stamp

MAX_DEPTH = 100
_WANTED = ("a config document must be a dict or a list, or text that holds a JSON object or "
           "array. Parse any other text first, and leave out what you can't. Pass None when "
           "the source couldn't read the config")

# a key whose value names what the rest of its object holds, the ones that a
# reader needs most first. `hostname` and `username` don't match
_LABELS = ("name", "key", "field", "option", "param", "parameter", "property", "attribute",
           "attr", "variable", "var", "setting", "id", "label", "title", "type", "kind")
_SAYS_WHAT = {"label", "title", "type", "kind"}     # beside a `key`, which is then the name
# a key whose value is one, when something beside it says of what
_VALUES = "value|val|data|content|default|setting"


def _ends_with(words: str, whole: str) -> re.Pattern:
    """A key that is one of `words`, or ends with one: `option_name`,
    `currentValue`. `whole` are too short to look for at the end."""
    return re.compile(rf"(?:^|[-_ .@#])({words})s?$|(?-i:(?<=[a-z0-9])(?=[A-Z]))({words})s?$"
                      rf"|^({whole})$", re.I)


_LABEL = _ends_with("|".join(_LABELS), "n|k")
_VALUE = _ends_with(_VALUES, r"v|\$|_|[#$_]text")       # XML parsers write `#text` or `$`
_WORD = re.compile(r"[\w-]+")
_OWN_VALUE = re.compile(r"val(?:ue)?|v", re.I)
_YES = {"true", "yes", "1", "on"}
# `{"sensitive": true, "value": "..."}`
_MARK = re.compile("sensitive|encrypted", re.I)
# Names that redact_xml doesn't know. They can't go there: OPNsense's stored
# history would change
_MORE_NAMES = re.compile(r"communit(?:y|ies)|bearer|encrypted|jwt|cookie|"
                         r"(?:^|[-_])wep(?:$|[-_\d])", re.I)

# A string that is a secret's name and nothing else stays readable: some of
# _BEFORE, then _NAMES, then some of _AFTER, as in `wpa2_psk` or `passwordHash`.
# A word that isn't here can be the secret. So can a weak one that is alone or
# behind a name, such as `private` or the `admin` of `community_admin`.
_FIELD = re.compile(r"[A-Za-z0-9_-]{1,64}")
_FIELD_WORDS = re.compile(r"[A-Z]+\d*(?![a-z])|[A-Z]?[a-z]+\d*|\d+")
_NAMES = frozenset("""
    password passwords passwd passphrase passcode pass pwd pw psk secret secrets key keys token
    tokens hash seed otp totp auth authentication authorization community communities credential
    credentials cert certificate tls api bearer jwt""".split())
_BEFORE = frozenset("""
    admin user client server login enable public private shared preshared pre encrypted
    encryption wifi wlan wpa wpa2 wpa3 sae wep radius tacacs snmp snmpv3 ldap ike ipsec vpn wireguard openvpn ssh ssl bgp ospf vrrp
    hsrp ntp smtp db""".split())
_AFTER = frozenset("hash id name type file path length policy mode enabled string".split())
# what a `key` beside a `value` can also say
_SETTINGS = frozenset("""
    hostname domain name description interface address port mtu vlan mode speed duplex enabled
    timezone""".split())


class _Refused(Exception):
    """What a document can't hold, in words that quote nothing from it."""


# --- reading ------------------------------------------------------------------

def read(document: Any) -> dict | list | None:
    """`document` as plain dicts, lists, and text that can be stored. None for
    None. Raises TypeError or ValueError, whose words quote nothing from it."""
    if document is None:
        return None
    # an error is raised outside the `except`, or it would carry the parser's,
    # which holds the whole document
    error: Exception
    try:
        if isinstance(document, str):
            return _parse(document)
        if isinstance(document, (Mapping, list, tuple)):
            return _plain(document)
        error = TypeError(f"{_WANTED}. This is {type(document).__name__}")
    except _Refused as e:
        error = ValueError(f"a config document can't hold {e}")
    except (ValueError, RecursionError):
        error = TypeError(f"{_WANTED}. This text isn't JSON")
    except TypeError as e:
        error = TypeError(str(e))
    raise error


_BRACKET = re.compile(r'"(?:[^"\\]|\\.)*+"?|[\[{]|[\]}]', re.S)


def _parse(text: str, room: int = MAX_DEPTH) -> dict | list:
    """The object or array that `text` holds as JSON. The parser would answer
    deep nesting with a RecursionError, so the depth is counted first."""
    text = text.lstrip("\ufeff \t\r\n")
    if not text.startswith(("{", "[")):
        raise ValueError("no object or array")
    depth = 0
    for m in _BRACKET.finditer(text):
        c = m[0]
        depth += 1 if c in "[{" else -1 if c in "]}" else 0
        if depth > room:
            raise _Refused(f"more than {MAX_DEPTH} levels")
    return _plain(json.loads(text, parse_constant=_no_constant, object_pairs_hook=_Pairs), room)


class _Pairs(list):
    """An object's pairs, so that a key that is there twice is seen."""


def _no_constant(name: str) -> Any:
    raise ValueError("not JSON")


def _text(value: str) -> str:
    """Half of a surrogate pair is legal in JSON and can't be stored."""
    return value.encode("utf-8", "replace").decode()


def _plain(value: Any, room: int = MAX_DEPTH) -> Any:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, str):
        return _text(value)
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise _Refused("a number that isn't finite")
        return float(value)
    if isinstance(value, (Mapping, list, tuple)):
        if room < 1:
            raise _Refused(f"more than {MAX_DEPTH} levels")
        if not isinstance(value, (Mapping, _Pairs)):
            return [_plain(v, room - 1) for v in value]
        out: dict[str, Any] = {}
        for k, v in value.items() if isinstance(value, Mapping) else value:
            if k is not None and not isinstance(k, (str, int, float)):
                raise TypeError(f"a config document's keys must be text, not {type(k).__name__}")
            name = _text(k) if isinstance(k, str) else str(k)
            if name in out:
                raise _Refused("two keys of one object that are the same as text")
            out[name] = _plain(v, room - 1)
        return out
    raise TypeError(f"a config document can't hold {type(value).__name__}; "
                    "pass text, numbers, dicts, and lists")


# --- redacting ----------------------------------------------------------------

def prepare(document: Any, key: bytes, secrets: Iterable[str] = ()) -> str:
    """The text to store for a document: sorted JSON, so that another order of
    an object's keys is no change. `secrets` are more names of secrets."""
    return _dump(_Rules(key, secrets).value(read(document)), indent=2)


def prepare_text(text: str, key: bytes, secrets: Iterable[str] = ()) -> str:
    """A string beside the document, such as a commit's message."""
    return _Rules(key, secrets).string(_text(text))


def prepare_again(text: str, key: bytes) -> str:
    """A stored text under newer rules (db._reredact_config_revisions)."""
    try:
        return prepare(text, key)
    except (TypeError, ValueError):     # nothing that this module wrote
        return prepare_text(text, key)


def _dump(data: Any, indent: int | None = None) -> str:
    return json.dumps(data, indent=indent, sort_keys=True, ensure_ascii=False, allow_nan=False)


# a key that `_unique` told from an equal one
_NUMBERED = re.compile(r"(.*redacted:[0-9a-f]{8}.*)( \(\d{1,3}\))", re.S)


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Two keys can come out equal. Both stay, numbered by what is stored
    below them, which says nothing about the keys that they were."""
    names = [k for k, _ in pairs]
    if len(set(names)) == len(names):
        return dict(pairs)
    out: dict[str, Any] = {}
    for name, value in sorted(pairs, key=lambda p: (p[0], _dump(p[1]))):
        free, n = name, 1
        while free in out or (n > 1 and free in names):
            n += 1
            free = f"{name} ({n})"
        out[free] = value
    return out


def _known_name(text: str) -> bool:
    """Whether `text` is a secret's name and nothing else."""
    if not _FIELD.fullmatch(text):
        return False
    words = [w.lower() for w in _FIELD_WORDS.findall(text)]
    while words and words[0] in _BEFORE:
        del words[0]
    named = bool(words) and words[0] in _NAMES
    while words and words[0] in _NAMES:
        del words[0]
    return named and all(w in _AFTER for w in words)


def _strings(value: Any, in_list: bool = False) -> Iterable[str]:
    """The strings that can say what lies beside `value`: itself, those of a
    list, and those inside a label's object at any depth. Of the objects in a
    list only the labels count, or one rule's `pass` would hide a whole config."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for k, v in value.items():
            if not (in_list and isinstance(v, str)) or _LABEL.search(k):
                yield from _strings(v, in_list)
    elif isinstance(value, list):
        for v in value:
            yield from _strings(v, True)


def _holds_objects(value: Any) -> bool:
    return isinstance(value, dict) or isinstance(value, list) and any(
        isinstance(v, (dict, list)) for v in value)


class _Rules:
    def __init__(self, key: bytes, secrets: Iterable[str] = ()) -> None:
        self.key, secrets = key, list(secrets)
        self.room = 80      # for documents in strings: half for the first, and so on
        more = [w for s in secrets for w in (
            rf"(?<![^\W_]){re.escape(s)}s?(?![^\W_])",
            rf"(?-i:(?<=[a-z0-9]){re.escape(s[:1].upper() + s[1:])}s?(?![a-z0-9]))")]
        self.more = re.compile("|".join(more), re.I) if more else None
        self.added = {s.lower() for s in secrets}

    def names(self, text: str) -> bool:
        """Whether a word of `text` is, or holds, a secret's name."""
        text = unicodedata.normalize("NFKC", text)
        return any(_SECRET_NAME_RE.search(w) or _MORE_NAMES.search(w)
                   for w in _WORD.findall(text)) or bool(self.more and self.more.search(text))

    def only_a_name(self, text: str) -> bool:
        return _known_name(text) or text.lower() in self.added

    def value(self, value: Any, hide: bool = False) -> Any:
        """`value` with its secrets stamped. `hide` is on below a secret's
        name: there every key and value is one, but for None, True, False,
        and what is empty."""
        if value is None or isinstance(value, bool):
            return value
        if isinstance(value, dict):
            return self.object(value, hide)
        if isinstance(value, list):
            return self.array(value, hide)
        if isinstance(value, str):
            return self.string(value, hide)
        return stamp(str(value), self.key) if hide else value

    def object(self, value: dict, hide: bool) -> dict:
        beside, shown = (True, None) if hide else self.beside(value)
        out = []
        for k, v in value.items():
            m = _NUMBERED.fullmatch(k)
            name = self.string(m[1], hide) + m[2] if m else self.string(k, hide)
            out.append((name, self.value(v, k != shown and (beside or self.names(k)))))
        return _unique(out)

    def beside(self, value: dict) -> tuple[bool, str | None]:
        """Whether something in this object says that the rest is a secret, and
        the key of the one label that stays readable."""
        labels = {k: (m[1] or m[2] or m[3]).lower() for k in value if (m := _LABEL.search(k))}
        valued = [k for k in value if _VALUE.search(k)]
        flat = all(map(_holds_objects, (value[k] for k in valued)))
        # a firewall rule's `"type": "pass"` is no name here. Beside a `value`
        # it is one, by the next rule
        named = any(self.names(s) for k, word in labels.items()
                    for s in self.said(value[k], flat, isinstance(value[k], dict) and bool(valued))
                    if (word, s) != ("type", "pass"))
        for k in value if valued and not named else ():
            # `{"secret": true, "value": "..."}`
            named = named or bool((self.only_a_name if flat else self.names)(k) or _MARK.search(k)) \
                and str(value[k]).lower() in _YES \
                or valued != [k] and any(map(self.names, self.said(value[k], flat)))

        def order(k: str) -> tuple[int, str]:
            return _LABELS.index(labels[k]) if labels[k] in _LABELS else len(_LABELS), k

        texts = sorted((k for k in labels if isinstance(value[k], str)), key=order)
        others = [k for k in labels if labels[k] not in _SAYS_WHAT]
        for k in texts:
            said = value[k]
            if not self.names(k):
                if named and self.names(said) and self.only_a_name(said):
                    return named, k
            # `key` is a secret's own name too. It's a label when it's the only
            # one, a `value` is there, and it says a name that is listed here
            elif k.lower() == "key" and others == [k] and any(
                    map(_OWN_VALUE.fullmatch, value)) and (
                    _known_name(said) or said.lower() in _SETTINGS):
                return named, k
        return named, None

    def said(self, value: Any, flat: bool, label: bool = False) -> Iterable[str]:
        """What `value` says about the object that it's in. It's `flat` without a
        `value` beside it, or with one that is an object, such as `settings` at
        the top of a config. There, one word deep in one section would hide all
        the others, so only a string, a list's bare names, and a label count."""
        if not flat or label or isinstance(value, str):
            return _strings(value)
        return [v for v in value if isinstance(v, str) and self.only_a_name(v)] \
            if isinstance(value, list) else []

    def array(self, value: list, hide: bool) -> list:
        says = [isinstance(v, str) and self.names(v) for v in value]
        if hide or True not in says:
            return [self.value(v, hide) for v in value]
        first = says.index(True)
        hidden = [i > first for i in range(len(value))]
        if len(value) == 2:         # in either order, and both if both name one
            hidden = [says[1], says[0]]
        return [self.value(v, h) for v, h in zip(value, hidden)]

    def string(self, text: str, hide: bool = False) -> str:
        from .snapshot import _scrub_urls, scrub_config     # it imports db, which imports this

        if not text or _ALREADY.fullmatch(text):
            return text
        if hide or _is_secret("", text):
            return stamp(text, self.key)
        if (inner := self.inner(text)) is not None:
            return inner
        if self.only_a_name(text):
            return text
        if self.names(text):        # which part is the secret isn't clear
            return stamp(text, self.key)
        out = "".join(_scrub_urls(part, self.key)[0] for part in re.split(r"(\r\n|\r|\n)", text))
        rest = scrub_config(out, keep_stamps=True, key=self.key)[0]
        return out if rest.splitlines() == out.splitlines() else stamp(text, self.key)

    def inner(self, text: str) -> str | None:
        """A document inside a string, redacted, or None if `text` isn't one.
        One in another one gets fewer levels: they are all walked at once."""
        if not text.lstrip("\ufeff \t\r\n").startswith(("{", "[")):
            return None
        try:
            data = _parse(text, self.room // 2)
        except (_Refused, ValueError, TypeError, RecursionError):
            return None
        room, self.room = self.room, self.room // 2
        try:
            return _dump(self.value(data))
        finally:
            self.room = room
