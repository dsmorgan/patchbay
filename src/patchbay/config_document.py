"""The stored form of a config that a collector hands to db.save_config (#643).

A document is structured data: a dict or a list. Each secret in it becomes a
keyed stamp of itself (redact.stamp), so a changed secret still shows as a
change and its value is never stored. What counts as one:

- everything below a secret's name (_SECRET_NAME_RE, which redact_xml uses too),
  keys as well as values;
- everything beside a name, as in `{"name": "password", "value": "..."}` or
  `["password", "..."]`;
- in any other string, a key or a value: what a line of a config would lose
  (snapshot.scrub_config), and the whole string if it has several lines.

Text isn't a document. It has too many forms to parse, and each one that a
parser gets wrong is a secret on disk.

When in doubt, a rule hides. The cost is a line that reads as a stamp. The rules
are safe to apply twice: a stamp stays as it is.

OPNsense's config.xml doesn't come through here, only through redact_xml. More
rules would give each stored revision another hash, and every install one false
change. tests/test_redact.py pins every rule that this module reaches to
redact.REDACTION_VERSION.
"""

from __future__ import annotations

import json
import math
import re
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
# `name=psk`, `"name": "psk"`
_PAIR = re.compile(r"(?<![\w.-])([\w.-]++)[\"']?\s*+[:=](?=\s*+[\"']?([^\"',;<>{}\[\]:=]*+))")
_OWN_VALUE = re.compile(r"val(?:ue)?|v", re.I)
_YES = {"true", "yes", "1", "on"}
# `{"sensitive": true, "value": "..."}`
_MARK = re.compile("sensitive|encrypted", re.I)
# Names that redact_xml doesn't know. They can't go there: OPNsense's stored
# history would change
_MORE_NAMES = re.compile(r"communit(?:y|ies)|bearer|encrypted|jwt|(?:^|[-_])wep(?:$|[-_\d])", re.I)
# `key SECRET` and `pass SECRET`, as devices write them, but not `key chain A` or
# `pass in on em0`. Elsewhere in a line, only before what looks like a secret
_BARE = re.compile(r"^\s*(?:key|auth|pwd?)\s+(?!chain\b)(?=\S)|(?<![^\W_])(?:key|auth|pwd?|pass)\s+"
                   r"(?=[^\s\d]*\d)(?=[^\sa-z]*[a-z])(?=\S{6})(?![\d.:/a-f]+(?:\s|$))", re.I)

# Words that a field's name is made of. A string of nothing else, such as
# `wpa2_psk` or `encrypted_password`, is a name and holds no secret, where the
# line rules would hide what follows the first keyword.
_FIELD = re.compile(r"[A-Za-z0-9_-]{1,64}")
_FIELD_WORDS = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")
_KNOWN_WORDS = frozenset("""
    password passwd passphrase passcode pass pwd pw psk secret key token hash seed otp totp auth
    authentication authorization community credential cert certificate tls ssl shared pre md5 sha
    encrypted encryption plain clear text value string name id type mode method policy length min
    max age expiry expire expires changed updated created last at file path url uri list set enabled
    required algorithm format version server client host user username login admin account group role
    wifi wlan wpa wep sae ssid radius tacacs ldap snmp snmpv rw ro bgp ospf hsrp vrrp ntp ike ipsec
    vpn wireguard openvpn ssh ssl api web http https db database mysql postgres redis smtp mail ftp
    sftp dhcp dns device system enable console remote local peer private public old new current
    primary secondary default config setting option hint reset rotation""".split())
_WEAK = {"private", "public"}       # a name's part, and also a common community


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
    """Whether `text` is a field's name and nothing else: only words that
    names are made of, and short numbers."""
    if not _FIELD.fullmatch(text) or text.lower() in _WEAK:
        return False
    words = [w.lower() for w in _FIELD_WORDS.findall(text)]
    return any(not w.isdigit() for w in words) and all(
        len(w) < 3 if w.isdigit() else w in _KNOWN_WORDS or w.removesuffix("s") in _KNOWN_WORDS
        for w in words)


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


class _Rules:
    def __init__(self, key: bytes, secrets: Iterable[str] = ()) -> None:
        self.key = key
        self.room = 80      # for documents in strings: half for the first, and so on
        more = [w for s in secrets for w in (
            rf"(?<![^\W_]){re.escape(s)}s?(?![^\W_])",
            rf"(?-i:(?<=[a-z0-9]){re.escape(s[:1].upper() + s[1:])}s?(?![a-z0-9]))")]
        self.more = re.compile("|".join(more), re.I) if more else None

    def names(self, text: str) -> bool:
        """Whether a word of `text` is a secret's name."""
        return any(_SECRET_NAME_RE.search(w) or _MORE_NAMES.search(w)
                   for w in _WORD.findall(text)) or bool(self.more and self.more.search(text))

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
        # a firewall rule's `"type": "pass"` is no name
        named = any(self.names(s) for k, word in labels.items() for s in _strings(value[k])
                    if (word, s) != ("type", "pass"))
        for k in value if valued and not named else ():
            # `{"secret": true, "value": "..."}`
            named = named or bool(self.names(k) or _MARK.search(k)) \
                and str(value[k]).lower() in _YES \
                or valued != [k] and any(map(self.names, _strings(value[k])))

        def order(k: str) -> tuple[int, str]:
            return _LABELS.index(labels[k]) if labels[k] in _LABELS else len(_LABELS), k

        texts = sorted((k for k in labels if isinstance(value[k], str)), key=order)
        names = [k for k in texts if labels[k] not in _SAYS_WHAT]
        for k in texts:
            # `key` is a secret's own name too. It's a label when nothing else
            # is and a `value` is there
            if self.names(k) and not (names == [k] and any(map(_OWN_VALUE.fullmatch, value))):
                continue
            if named and not (self.names(value[k]) and _known_name(value[k])):
                continue
            if not named and (not self.names(k) or len(value[k]) > 64
                              or re.search(r"\d", value[k])):
                continue
            return named, k
        return named, None

    def array(self, value: list, hide: bool) -> list:
        says = [isinstance(v, str) and self.names(v) for v in value]
        if hide or True not in says:
            return [self.value(v, hide) for v in value]
        first = says.index(True)
        hidden = [i > first for i in range(len(value))]
        if len(value) == 2:         # in either order
            hidden[0] = not says[0]
            if all(says) and not _known_name(value[0]):
                # one is the name, and the other a secret with a name's word in it
                hidden = [not re.search(r"\s", value[0]), not _known_name(value[1])]
        return [self.value(v, h) for v, h in zip(value, hidden)]

    def string(self, text: str, hide: bool = False) -> str:
        if not text or _ALREADY.fullmatch(text):
            return text
        if hide or _is_secret("", text):
            return stamp(text, self.key)
        inner, data = self.inner(text)
        if inner is not None:
            return inner
        if _known_name(text):
            return text
        body = text.rstrip("\r\n")
        if len(body.splitlines()) > 1:
            from .snapshot import CIPHER_PAT, HASH_PAT, SCRUB_TAGS, SECRET_PAT

            # a line can't say where its secret ends, or that the next one is it
            if self.names(body) or any(p.search(body) for p in (
                    SECRET_PAT, HASH_PAT, CIPHER_PAT, SCRUB_TAGS)):
                return stamp(text, self.key)
            return "".join(part if part in "\r\n" else self.scrubbed(part)
                           for part in re.split(r"(\r|\n)", text))
        # JSON that doesn't parse, and markup: what a name covers isn't clear
        if data and self.names(body) or any(
                self.names(tag) for tag in re.findall(r"<(?!redacted\b)/?([\w:.-]+)", body)) or (
                re.search(r"</|/>|<[!?]", body) and self.names(body)):
            return stamp(text, self.key)
        return self.line(body) + text[len(body):]

    def inner(self, text: str) -> tuple[str | None, bool]:
        """A document inside a string, redacted, and whether `text` looks like
        one. One in another one gets fewer levels: they are all walked at once."""
        if not text.lstrip("\ufeff \t\r\n").startswith(("{", "[")):
            return None, False
        try:
            data = _parse(text, self.room // 2)
        except (_Refused, ValueError, TypeError, RecursionError):
            return None, True
        room, self.room = self.room, self.room // 2
        try:
            return _dump(self.value(data)), True
        finally:
            self.room = room

    def line(self, text: str) -> str:
        """One line. After a secret's name and a `:`, `=`, or `{`, the rest of
        it goes, and all of it if a pair in it says `name=psk`."""
        pairs = _PAIR.findall(_STAMP.sub("", text))
        if len(pairs) > 1 and any(
                self.names(right) and _LABEL.search(left) or _VALUE.search(left) and self.names(text)
                for left, right in pairs):
            return stamp(text, self.key)
        last = 0
        for m in _SEPARATOR.finditer(text):
            if not m[0].startswith("redacted") and self.names(text[last:m.start()]):
                rest = text[m.end():]
                if re.search(r"\w", rest) and not _STAMPED.fullmatch(rest):
                    space = " " if m[0] == ":" or rest[:1] == " " else ""
                    text = text[:m.end()] + space + stamp(rest.strip(), self.key)
                break
            last = m.end()
        text = self.scrubbed(text)
        m = _BARE.search(text)
        if m and not _STAMPED.match(text, m.end()):
            text = f"{text[:m.end()]}<{stamp(text[m.end():], self.key)}>"
        return text

    def scrubbed(self, line: str) -> str:
        from .snapshot import scrub_config      # it imports db, which imports this

        return scrub_config(line, keep_stamps=True, key=self.key)[0]


_STAMP = re.compile(r"redacted(?::[0-9a-f]{8})?")
_STAMPED = re.compile(r"\W*redacted(?::[0-9a-f]{8})?\W*")
# where a value starts. A stamp's own colon doesn't count
_SEPARATOR = re.compile(r"redacted:[0-9a-f]{8}|[:=]|(?=\{)")
