"""The stored form of a config that a collector hands to db.save_config (#643).

A document is JSON-like data or text. Each secret in it becomes a keyed stamp
of itself (redact.stamp), so a changed secret still shows as a change and its
value is never stored.

JSON-like data is walked by its structure. Everything below a secret's name is
one, and so is everything beside a name that says so, as in
`{"name": "password", "value": "..."}`. It's stored with sorted keys, so
another key order is no change.

Text has too many forms to parse, so nothing here tries to. The rules for
Oxidized's configs apply (snapshot.scrub_config, which has redact_xml's), and
one that fails safe: after a secret's name and a `:`, `=`, or `{`, everything
goes, to the next line that is indented no deeper and is outside quotes and
brackets. That costs readable lines, never a secret.

The rules are safe to apply twice: a stamp stays as it is. OPNsense's
config.xml doesn't come through here, only through redact_xml. More rules would
give each stored revision another hash, and every install one false change.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

from .redact import _ALREADY, _SECRET_NAME_RE, _is_secret, stamp

# a key whose value names what the rest of its object holds:
# {"name": "password", "value": "..."}. `hostname` and `username` don't
_LABELS = "name|key|field|option|param|parameter|property|attribute|attr|setting|variable|var|" \
          "id|label|type|title"
_LABEL = re.compile(rf"(?:^|[-_ .])(?:{_LABELS})$|(?-i:(?<=[a-z0-9])(?=[A-Z]))(?:{_LABELS})$", re.I)
_NAME_MAX = 64      # longer text is a description, and names nothing
# a run that can be a token by itself, for the keys below a secret's name
_TOKEN = re.compile(r"(?=[^\d]*\d)[A-Za-z0-9+/=_-]{16,}")


def _names_a_secret(text: Any) -> bool:
    return isinstance(text, str) and len(text) <= _NAME_MAX and _has_name(text)


def _has_name(text: str) -> bool:
    """Whether a word of `text` is a secret's name, by redact_xml's rule."""
    return any(_SECRET_NAME_RE.search(word) for word in re.findall(r"[\w-]+", text))


def prepare(document: Any, key: bytes) -> str:
    """The text to store for `document`: JSON-like data (a dict, a list, or
    text that holds one) as sorted JSON, and any other text line by line.
    Raises TypeError or ValueError for what neither can hold."""
    check(document)
    data = _parsed(document) if isinstance(document, str) else document
    if data is None:
        text = _redact_text(document, key)
    else:
        text = json.dumps(_redact(data, key), indent=2, sort_keys=True, ensure_ascii=False,
                          allow_nan=False)
    # half of a surrogate pair is legal in JSON and can't be stored
    return text.encode("utf-8", "replace").decode()


def check(document: Any) -> None:
    if not isinstance(document, (str, Mapping, list, tuple)):
        raise TypeError("a config document must be text, a dict, or a list, or None when the "
                        f"source couldn't read it, not {type(document).__name__}")


def is_empty(document: Any) -> bool:
    """Whether a document says nothing: a device always has some config, so an
    empty answer is a failed read and never a change."""
    return document is None or (isinstance(document, str) and not document.strip()) \
        or (isinstance(document, (Mapping, list, tuple)) and not document)


def _parsed(text: str) -> Any:
    """The object or list that `text` holds as JSON, or None."""
    if not text.lstrip("\ufeff \t\r\n").startswith(("{", "[")):
        return None
    try:
        data = json.loads(text.lstrip("\ufeff"), parse_constant=_no_constant)
    except ValueError:
        return None
    return data if isinstance(data, (dict, list)) else None


def _no_constant(name: str) -> Any:
    raise ValueError(f"{name} isn't JSON")


# --- JSON-like data -----------------------------------------------------------

def _redact(value: Any, key: bytes, hide: bool = False) -> Any:
    """`value` with its secrets stamped. `hide` is on below a secret's name,
    where everything but an empty value, True, and False is one."""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, Mapping):
        return _redact_dict(value, key, hide)
    if isinstance(value, (list, tuple)):
        out = []
        for item in value:
            out.append(_redact(item, key, hide))
            # ["password", "..."] and ["set", "password", "5", "..."]
            hide = hide or _names_a_secret(item)
        return out
    if isinstance(value, (int, float)):
        return stamp(str(value), key) if hide else value
    if isinstance(value, str):
        return _redact_string(value, key, hide)
    raise TypeError(f"a config document can't hold {type(value).__name__}; "
                    "pass text, numbers, dicts, and lists")


def _redact_string(value: str, key: bytes, hide: bool) -> str:
    if not value or _ALREADY.fullmatch(value):
        return value
    if hide or _is_secret("", value):
        return stamp(value, key)
    inner = _parsed(value)
    if inner is not None:       # a document inside a string
        return json.dumps(_redact(inner, key), sort_keys=True, ensure_ascii=False,
                          allow_nan=False)
    return _redact_text(value, key)


def _redact_dict(value: Mapping, key: bytes, hide: bool) -> dict:
    labels = {k for k, v in value.items() if _LABEL.search(str(k)) and isinstance(v, str)}
    # every label counts here, also one that isn't readable below
    named = any(_names_a_secret(value[k]) for k in labels)
    # `key` is a secret's own name too, and a label only beside a `value`
    paired = any(re.fullmatch("val(ue)?s?", str(k), re.I) for k in value)
    out = {}
    for k, v in value.items():
        name = str(k)
        secret = bool(_SECRET_NAME_RE.search(name))
        if k in labels and (paired or not secret) and (_names_a_secret(v) or not (
                named or len(v) > _NAME_MAX or secret and re.search(r"\d", v))):
            hidden = hide       # it says what the others are
        else:
            hidden = hide or secret or named
        if (hide and _TOKEN.fullmatch(name)) or _is_secret("", name):
            name = stamp(name, key)         # {"tokens": {"<token>": {...}}}
        elif "://" in name:
            name = _redact_text(name, key)
        out[name] = _redact(v, key, hidden)
    return out


# --- text ---------------------------------------------------------------------

_STAMPED = re.compile(r"\W*redacted(?::[0-9a-f]{8})?\W*")
_STAMP = re.compile(r"redacted(?::[0-9a-f]{8})?")
# where a value starts. A stamp's own colon doesn't count
_SEPARATOR = re.compile(r"redacted:[0-9a-f]{8}|[:=]|(?=\{)")
# `name: psk`, `name="psk"`, or `<name>psk</name>`
_LABELED = re.compile(r"(?<![\w.-])([\w.-]++)[\"']?\s*+[:=]\s*+[\"']?([^\"',;<>{}\[\]]++)[\"']?"
                      r"|<([\w.-]++)[^<>]*+>([^<]*+)</\3>")
# a quote opens where no word is before it, unlike the one in `bob's`
_OPENS = re.compile(r"\\.|(?<!\w)[\"']|[\[\]{}()]")
_CLOSES = {q: re.compile(r"\\.|" + q) for q in "\"'"}
_HERE = re.compile(r"\W*<<[-~]?\s*[\"']?(\w+)")


def _redact_text(text: str, key: bytes) -> str:
    from .redact import redact_xml
    from .snapshot import scrub_config

    text, _ = redact_xml(text.rstrip("\r\n"), key)
    lines = _beside_labels(re.split(r"\r\n|\r|\n", text), key)
    return scrub_config("\n".join(_after_names(lines, key)), keep_stamps=True, key=key)[0]


def _after_names(lines: list[str], key: bytes) -> list[str]:
    """Stamp everything from a secret's name and its separator to the end of
    what belongs to it (_end), whatever its form."""
    out, i = [], 0
    while i < len(lines):
        line, at, last = lines[i], None, 0
        for m in _SEPARATOR.finditer(line):
            if not m.group().startswith("redacted") and _has_name(line[last:m.start()]):
                at = m.end()
                break
            last = m.end()
        end = i + 1 if at is None else _end(lines, i, at, _column(line) + 1)
        value = "\n".join([line[at:], *lines[i + 1:end]]) if at is not None else ""
        if re.search(r"\w", value) and not _STAMPED.fullmatch(value):
            space = " " if line[at - 1] == ":" or line[at:at + 1] == " " else ""
            out.append(line[:at] + space + stamp(value.strip(), key))
        else:
            out += lines[i:end]
        i = end
    return out


def _beside_labels(lines: list[str], key: bytes) -> list[str]:
    """Stamp every line beside one that names a secret, as `- name: password`
    does for `value: ...` above or below it."""
    out = list(lines)
    done: dict[int, int] = {}       # column -> the end of the last block there
    for i, line in enumerate(lines):
        m = next((m for m in _LABELED.finditer(line) if _LABEL.search(m[1] or m[3])
                  and _names_a_secret((m[2] or m[4] or "").strip())), None)
        if m is None:
            continue
        column = _column(line)
        beside = []
        if re.search(r"\w", _STAMP.sub("", line[:m.start()] + line[m.end():])):
            beside.append(i)        # the value can be in the same line
        if i >= done.get(column, 0):
            start = i
            while start and _column(lines[start]) == _indent(lines[start]) and (
                    not lines[start - 1].strip() or _column(lines[start - 1]) >= column):
                start -= 1
            done[column] = _end(lines, i, m.start(), column)
            beside += [n for n in range(start, done[column]) if n != i]
        for n in beside:
            at = _column(lines[n])
            if lines[n][at:] and not _STAMPED.fullmatch(lines[n][at:]):
                out[n] = lines[n][:at] + stamp(lines[n][at:], key)
    return out


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def _column(line: str) -> int:
    """Where a line's own text starts: past the `- ` of a list item, whose
    other keys are in the same column."""
    return re.match(r"\s*+(?:- +)*+", line).end()


def _end(lines: list[str], i: int, at: int, column: int) -> int:
    """The line after the last one that belongs to what starts in line `i` at
    `at`: each line that is indented to `column` or deeper, a list right below,
    and everything to the end of an open quote, bracket, here-document, or
    continued line."""
    text = lines[i][at:]
    here = m[1] if (m := _HERE.match(text)) else None
    quote, depth = _open("" if here else text, "", 0)
    end = n = i + 1
    while n < len(lines):
        line = lines[n]
        inside = quote or depth or here or text.endswith("\\") or _indent(line) >= column or (
            _indent(line) == column - 1 and line.lstrip().startswith("-"))
        if line.strip() and not inside:
            break
        if here:
            here = None if line.strip() == here else here
        else:
            quote, depth = _open(line, quote, depth)
        n, text = n + 1, line
        if line.strip():
            end = n                 # blank lines at the end don't belong to it
    return end


def _open(line: str, quote: str, depth: int) -> tuple[str, int]:
    """The quote and the number of brackets that are open after `line`."""
    at = 0
    while m := (_CLOSES[quote] if quote else _OPENS).search(line, at):
        at, c = m.end(), m.group()
        if quote:
            quote = "" if c == quote else quote
        elif c in "\"'":
            quote = c
        elif len(c) == 1:
            depth = depth + 1 if c in "[{(" else max(0, depth - 1)
    return quote, depth
