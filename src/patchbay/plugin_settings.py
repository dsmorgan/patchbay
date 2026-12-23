"""The settings that a plugin declares (#644, ADR-0008): the kinds of field,
the check of a declaration, and the values that a stored entry comes to.

A plugin lists its fields in `settings_fields`:

    settings_fields = (
        Address("address", "Address", example="https://ipam.example.net"),
        Secret("token", "API token"),
    )

and reads the values with `settings.values_for(self.name)`. Everything else
is patchbay's: sources.py decides where a credential may go, settings_store.py
stores the entry and encrypts the secrets, and source_view.py has the form.

The declaration can change with the plugin's version, and the stored entry
stays as it is. So a value is only ever read as what the plugin declares now:
a secret comes from the encrypted credential, and anything else from the
entry, never the other way around.

Nothing here quotes a value, or the plugin's own text, in an error.
"""

from __future__ import annotations

import re
from dataclasses import KW_ONLY, dataclass, replace
from types import MappingProxyType
from typing import Any, Mapping

from . import sources as src

FIELDS_MAX = 30
LABEL_MAX, HELP_MAX, VALUE_MAX = 60, 300, 10_000
FIELD_NAME = re.compile(r"[a-z][a-z0-9_]{0,39}")


@dataclass(frozen=True)
class Address:
    """Where the source is: a URL with http:// or https://, or with `bare`,
    a name or an IP address with an optional port. It can't hold a login."""
    name: str
    label: str
    _: KW_ONLY
    help: str = ""
    required: bool = True
    default: str = ""
    example: str = ""
    bare: bool = False


@dataclass(frozen=True)
class Text:
    """One line of text that anyone who can open Settings may read."""
    name: str
    label: str
    _: KW_ONLY
    help: str = ""
    required: bool = True
    default: str = ""
    example: str = ""


@dataclass(frozen=True)
class Choice:
    """One of `options`, which maps each value to what the form calls it."""
    name: str
    label: str
    _: KW_ONLY
    options: Mapping[str, str]
    help: str = ""
    required: bool = True
    default: str = ""


@dataclass(frozen=True)
class Switch:
    """On or off."""
    name: str
    label: str
    _: KW_ONLY
    help: str = ""
    default: bool = False


@dataclass(frozen=True)
class Secret:
    """A password, a token, or a user name: encrypted, and never shown again.
    It has no default, because a default would be in the plugin's code."""
    name: str
    label: str
    _: KW_ONLY
    help: str = ""
    required: bool = True


Field = Address | Text | Choice | Switch | Secret
_KINDS = (Address, Text, Choice, Switch, Secret)


class BadDeclaration(ValueError):
    """A declaration that patchbay doesn't take, and why, in patchbay's words."""


@dataclass(frozen=True)
class Values:
    """One plugin's settings: a read-only value for each field that it
    declares, None for one that isn't set. `secrets` names the ones that
    sources.hide masks."""
    values: Mapping[str, Any]
    secrets: tuple[str, ...] = ()

    def __repr__(self) -> str:      # never a secret through a repr
        return f"Values({', '.join(self.values)})"


# --- the declaration ----------------------------------------------------------------

def _line(v: Any, most: int, *, empty: bool = True) -> bool:
    return isinstance(v, str) and len(v) <= most and v.isprintable() and (empty or bool(v.strip()))


def check_declaration(raw: Any) -> tuple[Field, ...]:
    """The fields that a plugin declares, or BadDeclaration. The copy is
    patchbay's: a plugin that changes its options later changes nothing."""
    if not isinstance(raw, (tuple, list)):
        raise BadDeclaration("its settings_fields isn't a list of fields")
    if len(raw) > FIELDS_MAX:
        raise BadDeclaration(f"it declares more than {FIELDS_MAX} settings")
    out: list[Field] = []
    for n, f in enumerate(raw, 1):
        def bad(why: str) -> BadDeclaration:
            return BadDeclaration(f"setting {n} that it declares {why}")

        if type(f) not in _KINDS:
            raise bad("isn't an Address, Text, Choice, Switch, or Secret")
        if not isinstance(f.name, str) or not FIELD_NAME.fullmatch(f.name):
            raise bad("has a name that isn't 1 to 40 lowercase letters, digits, and "
                      "underscores that start with a letter")
        if any(f.name == other.name for other in out):
            raise bad("has the name of an earlier one")
        if not _line(f.label, LABEL_MAX, empty=False):
            raise bad(f"needs a label: one line of up to {LABEL_MAX} characters")
        if not _line(f.help, HELP_MAX):
            raise bad(f"has a help text that isn't one line of up to {HELP_MAX} characters")
        if not isinstance(f, Switch) and not isinstance(f.required, bool):
            raise bad("has a required that isn't True or False")
        if isinstance(f, (Address, Text)) and not _line(f.example, HELP_MAX):
            raise bad(f"has an example that isn't one line of up to {HELP_MAX} characters")
        if isinstance(f, Address) and not isinstance(f.bare, bool):
            raise bad("has a bare that isn't True or False")
        if isinstance(f, Choice):
            if not isinstance(f.options, Mapping) or not f.options or not all(
                    _line(k, LABEL_MAX, empty=False) and _line(v, LABEL_MAX, empty=False)
                    for k, v in f.options.items()):
                raise bad("needs options: each value, and what to call it, in one line of up to "
                          f"{LABEL_MAX} characters")
            f = replace(f, options=MappingProxyType(dict(f.options)))
        if isinstance(f, Switch):
            if not isinstance(f.default, bool):
                raise bad("has a default that isn't True or False")
        elif not isinstance(f, Secret):
            if not isinstance(f.default, str):
                raise bad("has a default that isn't text")
            if f.default:
                try:
                    check_value(f, f.default)
                except ValueError:
                    raise bad("has a default that it doesn't take itself") from None
        out.append(f)
    return tuple(out)


# --- a value ------------------------------------------------------------------------

def check_value(f: Field, v: Any) -> str | bool:
    """A value of a field that isn't a secret, as it is stored, or ValueError
    with a sentence. Whether an empty one may stay empty is `missing`'s."""
    if isinstance(f, Switch):
        if not isinstance(v, bool):
            raise ValueError("This must be on or off.")
        return v
    if not isinstance(v, str):
        raise ValueError("This must be text.")
    v = v.strip()
    if not v:
        return ""
    if len(v) > VALUE_MAX:
        raise ValueError(f"This is longer than {VALUE_MAX} characters.")
    if isinstance(f, Choice):
        if v not in f.options:
            raise ValueError("This isn't one of the choices.")
    elif isinstance(f, Address):
        return src.typed_address(v, f.example or ("nas.example.net:8000" if f.bare else
                                                  "https://nas.example.net"), not f.bare)
    elif not v.isprintable():
        raise ValueError("This has a control character in it.")
    return v


def check_secret(v: str) -> str:
    """A secret that someone entered, or ValueError with a sentence."""
    if len(v) > VALUE_MAX:
        raise ValueError(f"This is longer than {VALUE_MAX} characters.")
    if not v.isprintable():
        raise ValueError("This has a control character in it.")
    return v


def missing(f: Field, v: Any) -> bool:
    return not isinstance(f, Switch) and f.required and not v


def secret_names(fields: tuple[Field, ...]) -> tuple[str, ...]:
    return tuple(f.name for f in fields if isinstance(f, Secret))


def current(f: Field, stored: Mapping[str, Any]) -> str | bool:
    """What a stored entry says for a field that isn't a secret, or its
    default when the entry is from before the field."""
    return check_value(f, stored[f.name]) if f.name in stored else f.default


def resolve(fields: tuple[Field, ...], stored: Mapping[str, Any],
            credential: Mapping[str, Any]) -> tuple[Values, list[str]]:
    """What the plugin gets, and the labels of the fields that someone must
    fill in first. A value that this version of the plugin doesn't take is
    one of those: a default in its place could read something else."""
    values: dict[str, Any] = {}
    wrong = []
    for f in fields:
        if isinstance(f, Secret):
            v = credential.get(f.name)
        else:
            try:
                v = current(f, stored)
            except ValueError:
                values[f.name] = None
                wrong.append(f.label)
                continue
        values[f.name] = v if isinstance(v, bool) else v or None
        if missing(f, v):
            wrong.append(f.label)
    return Values(MappingProxyType(values), secret_names(fields)), wrong


def show(f: Field | None, v: Any) -> str:
    """A stored value in words, of a field that may not be declared anymore.
    Never called for a secret."""
    if isinstance(v, bool):
        return "on" if v else "off"
    return f.options.get(v, v) if isinstance(f, Choice) else v
