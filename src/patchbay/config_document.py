"""The stored form of a config that a collector hands to db.save_config (#643).

A document is structured data: a dict or a list. Each secret in it becomes a
keyed stamp of itself (redact.stamp), so a changed secret still shows as a
change and its value is never stored. What counts as one:

- everything below a secret's name, keys as well as values;
- everything in an object that has a `value` (_VALUE) and, at any depth beside it,
  a key or a text that names a secret: `{"name": "password", "value": "..."}`,
  `{"is_secret": true, "value": "..."}`;
- everything beside a label (_LABEL, _TEXT_LABEL) that names one;
- what follows a name in a list, and both items of two: `["password", "..."]`;
- any other string, a key or a value, that names a secret, whole: `pin 4711`
  doesn't say which part is the secret;
- in a string that names none, the logins and tokens in its URLs. If it holds a
  token (_TOKEN), or anything else that a line of a config would lose
  (snapshot.scrub_config), the whole string.

One check decides what names a secret: _Rules.names. It's broad, and it stays
broad: each time that a rule here was narrowed to keep something readable, a
secret came through.

Text isn't a document. It has too many forms to parse, and each one that a
parser gets wrong is a secret on disk.

So the rules hide too much, up to a whole object. The cost is a line that reads as
a stamp, and a change still shows. Only _EXACT, _NO_NAMES, what is beside a text in
one of _HOLDERS or a firewall rule's `"type": "pass"`, a list's items before the
name, and what is empty, None, True, or False stay readable. The rules are safe to
apply twice: a stamp stays as it is.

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
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from .redact import _ALREADY, _SECRET_NAME_RE, _is_secret, stamp

MAX_DEPTH = 100
Mask = Callable[[str], str] | None
_WANTED = ("a config document must be a dict or a list, or text that holds a JSON object or "
           "array. Parse any other text first, and leave out what you can't. Pass None when "
           "the source couldn't read the config")

# a key whose value names what the rest of its object holds, the ones that a
# reader needs most first. `hostname` and `username` don't match
_LABELS = ("name", "key", "field", "option", "param", "parameter", "property", "attribute",
           "attr", "attrib", "variable", "var", "setting", "id", "label", "title", "type", "kind")
# Labels that hold values, each with its own name, and not a name: NetBox's. Exact
# strings, because any other label can be a schema: `{"fields": {"password": "text"}}`
_HOLDERS = {"custom_fields"}
# These are labels only with a text, or a list of them. A tree of `nodes` or a list
# of `items` holds the config itself
_TEXT_LABELS = ("tag", "element", "node", "path", "xpath", "prompt", "column", "item",
                "definition", "question")
# a key whose value is one, when something beside it says of what
_VALUES = "value|val|data|content|default|setting"


def _ends_with(words: str, whole: str) -> re.Pattern:
    """A key that is one of `words`, or ends with one: `option_name`,
    `currentValue`. `whole` are too short to look for at the end."""
    return re.compile(rf"(?:^|[-_ .@#])({words})s?$|(?-i:(?<=[a-z0-9])(?=[A-Z]))({words})s?$"
                      rf"|^({whole})$", re.I)


_LABEL = _ends_with("|".join(_LABELS), "n|k")
_TEXT_LABEL = _ends_with("|".join(_TEXT_LABELS), "tagname")
_VALUE = _ends_with(_VALUES, r"v|\$|_|[#$_]text")       # XML parsers write `#text` or `$`
_WORD = re.compile(r"[\w-]+")
# Names that redact_xml doesn't know. They can't go there: OPNsense's stored
# history would change
_MORE_NAMES = re.compile(r"communit(?:y|ies)|bearer|encrypted|sensitive|jwt|cookie|"
                         r"csrf|phrase|activation[-_]?code|session[-_]?ids?(?-i:(?![a-z]))|"
                         r"(?:^|[-_\d]|(?-i:(?<=[a-z])(?=[A-Z])))(?:wep|creds?|pmk|sae|wpa|sid|ticket)"
                         r"(?:$|[-_\d]|(?-i:(?=[A-Z])))", re.I)
# Tokens that their form gives away, whatever is before them: a JWT, GitHub's, an AWS
# key's ID, and a login in base64. The word after `Basic` needs a capital inside, a
# digit, or a `=`, or it can be any word. A JWT is looked for once in each run of word
# characters, or a long run would take quadratic time
_TOKEN = re.compile(r"(?<![\w-])(?=[\w-]*?eyJ)[\w-]++\.eyJ[\w-]+\.|(?:gh[opsur]|github_pat)_[A-Za-z0-9]{16}|"
                    r"AKIA[A-Z0-9]{16}|"
                    r"[Bb]asic\s+(?=[A-Za-z0-9+/]*(?:[a-z0-9+/][A-Z]|\d|=))[A-Za-z0-9+/]{8}")

# Words that hold a secret's name by chance
_NO_NAMES = {"authoritative"}
# Strings that name a secret and are nothing else, without case, `-`, and `_`. Only
# the string itself stays readable for it, never what is beside it
_EXACT = frozenset("""
    password passwd passphrase passcode pass psk secret secrets token tokens key keys apikey
    apitoken accesstoken auth authorization community communities snmpcommunity credential
    credentials certificate privatekey publickey presharedkey sharedsecret clientsecret
    secretkey wpapsk wpa2psk wpapassphrase adminpassword userpassword encryptedpassword
    passwordhash""".split())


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

def prepare(document: Any, key: bytes, secrets: Iterable[str] = (), mask: Mask = None) -> str:
    """The text to store for a document: sorted JSON, so that another order of
    an object's keys is no change. `secrets` are more names of secrets. `mask`
    takes known secrets out of a text: what it changes is stamped whole."""
    return _dump(_Rules(key, secrets, mask).value(read(document)), indent=2)


def prepare_text(text: str, key: bytes, secrets: Iterable[str] = (), mask: Mask = None) -> str:
    """A string beside the document, such as a commit's message."""
    return _Rules(key, secrets, mask).string(_text(text))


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


def _flat(value: Any) -> bool:
    """A text, or a list with nothing below its items."""
    return isinstance(value, str) or isinstance(value, list) and not any(
        isinstance(v, (dict, list)) for v in value)


class _Rules:
    def __init__(self, key: bytes, secrets: Iterable[str] = (), mask: Mask = None) -> None:
        self.key, self.mask, secrets = key, mask, list(secrets)
        self.room = 80      # for documents in strings: half for the first, and so on
        more = [w for s in secrets for w in (
            rf"(?<![^\W_]){re.escape(s)}s?(?![^\W_])",
            rf"(?-i:(?<=[a-z0-9]){re.escape(s[:1].upper() + s[1:])}s?(?![a-z0-9]))")]
        self.more = re.compile("|".join(more), re.I) if more else None
        self.added = {s.lower() for s in secrets}
        self.known: dict[tuple[int, bool], tuple[Any, bool]] = {}

    def names(self, text: str) -> bool:
        """Whether a word of `text` is, or holds, a secret's name."""
        text = unicodedata.normalize("NFKC", text)
        return any((_SECRET_NAME_RE.search(w) or _MORE_NAMES.search(w))
                   and w.lower() not in _NO_NAMES
                   for w in _WORD.findall(text)) or bool(self.more and self.more.search(text))

    def says(self, value: Any, own: bool = False) -> bool:
        """Whether a key or a text in `value`, at any depth, names a secret. With
        `own`, a key that holds a text of its own doesn't count: `{"password": "x"}`
        does not, and `{"password": true}` and `{"password": {...}}` do."""
        if isinstance(value, str):
            return self.names(value)
        if not isinstance(value, (dict, list)):
            return False
        at = id(value), own
        if at not in self.known:            # each level asks about all that is below
            if isinstance(value, list):
                found = any(self.says(v, own) for v in value)
            else:
                found = any(self.names(k) and not (own and v and isinstance(v, str))
                            or self.says(v, own) for k, v in value.items())
            self.known[at] = value, found
        return self.known[at][1]

    def readable(self, text: str) -> bool:
        """Whether `text` is a name on the list, and so no secret."""
        return re.sub("[-_]", "", text.lower()) in _EXACT or text.lower() in self.added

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
        return stamp(str(value), self.key) if hide or self.masked(str(value)) else value

    def masked(self, text: str) -> bool:
        return self.mask is not None and self.mask(text) != text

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
        the key of the one label that stays readable. One of _HOLDERS can
        hold a secret of its own, which says nothing about the rest."""
        labels = {k: (m[1] or m[2] or m[3]).lower() for k, v in value.items()
                  if (m := _LABEL.search(k) or (_flat(v) and _TEXT_LABEL.search(k)))}
        named = any(self.says(value[k], own=k in _HOLDERS) for k in labels
                    if (k.lower(), value[k]) != ("type", "pass"))    # a firewall's rule
        naming = [k for k in value if self.names(k) or self.says(value[k])]
        named = named or any(k != v for v in value if _VALUE.search(v) for k in naming[:2])

        def order(k: str) -> tuple[int, str]:
            return _LABELS.index(labels[k]) if labels[k] in _LABELS else len(_LABELS), k

        for k in sorted(labels, key=order) if named else ():
            if isinstance(value[k], str) and not self.names(k) and self.readable(value[k]):
                return named, k
        return named, None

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
        if hide or _is_secret("", text) or self.masked(text):
            return stamp(text, self.key)
        if (inner := self.inner(text)) is not None:
            return inner
        if self.readable(text):
            return text
        if self.names(text):        # which part is the secret isn't clear
            return stamp(text, self.key)
        out = "".join(_scrub_urls(part, self.key)[0] for part in re.split(r"(\r\n|\r|\n)", text))
        rest = scrub_config(out, keep_stamps=True, key=self.key)[0]
        if _TOKEN.search(out) or rest.splitlines() != out.splitlines():
            return stamp(text, self.key)
        return out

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
