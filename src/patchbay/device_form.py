"""**Add a device**'s form (#673): which name and address it means.

An SNMP credential, and maybe a login's password, go to the address, and the
form can say one twice: in **Hostname or IP address**, the main field, and in
**Address**. `settle` is the one gate to the engine, for every form and any
direct POST. It draws two kinds of page:

- A *settled* page shows one address, or none yet, for its main field. It
  carries both in one marker, `settled`.
- A *question* carries no marker, and neither does an error while the main
  field isn't the settled one: what an earlier page said counts no more.

What a posted form does, by its main field and its **Address** (or the address
that you picked). "Another" main field is one that the page didn't settle:

    main field           Address                          Add         Look up
    -------------------  -------------------------------  ----------  --------
    the settled          as the page showed it            SEND        look
    hostname             another one: your latest edit    SEND        look [2]
                         empty                            look        look
    another hostname     empty, or as the page showed it  look        look
                         another one                      look [2]    look [2]
    the settled address  any: the main field follows it   SEND        look
    another address      empty, that same one, or as the
                         page showed it                   SEND        look
                         another one                      ask         ask
    either settled one   a hostname: the main field
                         follows it                       look        look
    any hostname         one typed and another picked     ask         ask
    empty, or no name
    or address           any                              error       error

    SEND  only with a Name, and not one that patchbay filled in for another
          main field: that is a look.
    look  ask DNS, and draw a settled page. What DNS gives replaces the address
          that the page showed.
    [2]   ask, if DNS doesn't give that address. For the settled hostname, an
          address stays when DNS gives none at all.

A neighbor's row has no main field: its Address is one, or else its Name, and a
row without both is looked up, never sent. If its Address can't be used, the error
shows it in both fields, with a marker of its own (`TYPO` and that text), and the
field that you correct counts. Only that very text is dropped for it: anything else
that can't be used is an error, in either field. A main field that you emptied is an
error, not a row.

So nothing is sent after a question that you didn't answer. A question has no
marker, so its main field is "another" one, and the only SEND left is for an
address with which nothing on the form differs. On a question about an address,
**Address** always differs. An answer (`use`: the hostname or the address that
is right) draws a settled page, and never sends.

A browser can post any marker, and any `filled_name` (the name that patchbay
filled in). They only spare the poster a question about the poster's own
fields: what goes to the engine is always what those say.

**Name** is only what the device is called: another name than the main field's
is no disagreement, and the page shows it beside the address. A lookup sends a
DNS query and nothing else (name_lookup).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

from . import name_lookup
from .dns_fallback import name_key
from .settings_store import ipaddress_text

SETTLED, FILLED = "settled", "filled_name"
MARKERS = (SETTLED, FILLED)
TYPO = "!"      # `settled` on the error about a row's Address: this, and what it said
WANTED = "Enter a hostname, such as core1.example.net, or an IP address."
ASCII_ONLY = ("patchbay takes a hostname only in ASCII letters. For a name with other letters, "
              "enter its encoded form, which starts with xn--.")


@dataclass
class Settled:
    form: dict[str, str]
    ready: bool = False         # the name and the address can go to the engine
    error: str = ""             # a field that can't be used
    at: str = ""                # which one: "host", "address", or "name"
    ask: str = ""               # what disagrees, and each answer: (`use`, its button)
    choices: list[tuple[str, str]] = field(default_factory=list)
    text: str = ""              # what the lookup found
    warn: bool = False
    picks: list[str] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        """Whether you only have to check the form and add the device."""
        return bool(self.text and self.form["name"] and self.form["address"])


def _ip(text: str) -> str | None:
    return ipaddress_text(text.strip("[]"))


def _key(text: str) -> str:
    """A main field as patchbay compares it."""
    return _ip(text) or name_key(text)


def _unusable(text: str) -> str:
    if _ip(text):
        return (f"{_ip(text)} can't be a device's own address: it is a loopback, link-local, "
                "multicast, or reserved one.")
    return (WANTED if not text else ASCII_ONLY if not text.isascii() else
            f"{text[:80]} is neither a hostname nor an IPv4 or IPv6 address.")


def _bad_address(text: str) -> str:
    return (_unusable(text) if _ip(text) or not text.isascii() else
            "Address takes an IPv4 or IPv6 address, or a hostname that DNS knows.")


def _usable(text: str) -> bool:
    return name_lookup.possible(_ip(text)) if _ip(text) else name_lookup.hostname(text) is not None


def _marked(f: Mapping[str, str]) -> dict[str, str]:
    """The form of a settled page."""
    return {**f, SETTLED: f"{_key(f['host'])} {f['address'] or f['pick']}"}


def _buttons(values: Any) -> list[tuple[str, str]]:
    return [(v, f"Use {v}") for v in values]


def settle(posted: Mapping[str, str]) -> Settled:
    """What the posted form means: see the table above. `do` asks for a look
    at DNS, and `use` answers a question."""
    f = {**dict.fromkeys(("host", "name", "address", "pick", *MARKERS), ""), **posted}
    use, looking = f.pop("use", ""), bool(f.pop("do", ""))
    mark, f[SETTLED] = f[SETTLED], ""       # until a page settles the form again
    for k in ("address", "pick"):
        f[k] = _ip(f[k]) or f[k]
    if "host" not in posted:                # a neighbor's row
        looking = looking or not (f["name"] and _ip(f["address"]))
        if f["address"] and not _usable(f["address"]):
            f["host"], mark = f["address"], f"{TYPO} {f['address']}"
        else:
            f |= {"host": f["address"] or f["name"], "address": _ip(f["address"]) or ""}
    if mark.partition(" ")[0] == TYPO:      # the field that you corrected counts
        typo, mark = mark[len(TYPO):].strip(), ""
        bad = [f[k] for k in ("host", "address") if f[k] and not _usable(f[k])]
        wrong = list(dict.fromkeys(v for v in bad if v != typo))    # what the row didn't say
        if len(bad) == len([k for k in ("host", "address") if f[k]]) and len(wrong) < 2:
            again = "".join(wrong) or (typo if bad else "")
            return Settled({**f, "host": again, "address": again,
                            SETTLED: f"{TYPO} {again}"}, error=_unusable(again), at="host")
        if wrong:       # beside a field that can be used, or two of them: neither is dropped
            main = f["host"] == wrong[0]
            return Settled({**f, SETTLED: f"{TYPO} {typo}"}, at="host" if main else "address",
                           error=(_unusable if main else _bad_address)(wrong[0]))
        for k in ("host", "address"):
            f[k] = "" if f[k] in bad else f[k]
        f["host"] = f["host"] or f["address"]
    main, _, last = mark.partition(" ")
    if use:
        looking = True
        f |= {"pick": "", "address": _ip(use) or ""}
        if not (f["address"] and name_lookup.hostname(f["host"])):
            f["host"] = use
    if not f["address"]:
        f["address"], f["pick"] = f["pick"], ""
    elif f["pick"] in (f["address"], last):     # the page picked it: Address is later
        f["pick"] = ""

    same = bool(main) and _key(f["host"]) == main       # the settled main field
    if f["address"] and not _usable(f["address"]):
        return Settled({**f, SETTLED: mark if same else ""}, at="address",
                       error=_bad_address(f["address"]))
    # `name`: without one that patchbay filled in for another main field
    name, old = "" if f["name"] == f[FILLED] else f["name"], ""
    if not same:
        if main and f["address"] == last:
            old, f["address"] = last, ""
    elif f["address"] in ("", last) or (_ip(f["address"]) and not _ip(f["host"])):
        name = f["name"]
    elif _ip(f["address"]):                     # both are addresses: the main field follows
        f["host"], old = f["address"], last
    else:                                       # a hostname: looked up as another main field
        f |= {"host": f["address"], "address": f["pick"], "pick": ""}
        name, old, same = f["name"], last, False

    if not _usable(f["host"]):
        return Settled({**f, "name": name}, at="host", error=_unusable(f["host"]))
    if ip := _ip(f["host"]):
        other = next((a for a in (f["address"], f["pick"]) if a not in ("", ip)), "")
        if other:
            return Settled({**f, "address": other, "pick": ""}, choices=_buttons((ip, other)),
                           ask=f"Hostname or IP address says {ip}, and Address says {other}.")
        f |= {"host": ip, "name": name, "address": ip, "pick": ""}
        return _ready(f) if name and not looking else _name_of(f, ip, old)

    f["name"] = name
    if same and not looking and name and f["address"] and not f["pick"]:
        return _ready(f)
    if _key(f["address"]) == _key(f["host"]):
        f |= {"address": "", "pick": ""}
    if same and f["address"] == last:
        old, f["address"] = last, ""
    return _addresses_of(f, name_lookup.hostname(f["host"]) or "", old, same, bool(use))


def _ready(f: dict[str, str]) -> Settled:
    name, address = f["name"], f["address"]
    error = (ASCII_ONLY if not name.isascii() else
             f"Name says {name}, and the address is {address}. Enter the device's name."
             if _ip(name) not in (None, address) else "")
    return Settled(_marked(f), ready=not error, error=error, at="name" if error else "")


# --- DNS -----------------------------------------------------------------------------

def _look_up(ask: Any) -> tuple[Any, str]:
    """What DNS answers now, or None and why there is no answer."""
    try:
        return ask(), ""
    except name_lookup.TimedOut:
        return None, "DNS didn't answer in time."
    except name_lookup.NoAnswer:
        return None, "DNS didn't answer, or answered with an error."
    except name_lookup.Busy:
        return None, "Other lookups are still waiting on DNS."


def _find(name: str) -> tuple[name_lookup.Answer | None, str]:
    """The addresses of `name`, and what to say when there are none."""
    if name_lookup.own_name(name):
        return name_lookup.Answer(()), (
            f"{name} is also the name of one of patchbay's own containers, so patchbay can't "
            "look it up.")
    answer, why = _look_up(lambda: name_lookup.addresses(name, fresh=True))
    if answer is not None and not answer.addresses:
        why = (f"DNS answers {name} only with addresses that patchbay doesn't fill in, such as "
               "loopback." if answer.unusable else f"DNS has no address for {name}.")
    return answer, why


def _internet(found: tuple[str, ...]) -> str:
    return (" That is on the internet. Add it only if it is your device: the SNMP credential goes "
            "there." if len(found) == 1 and name_lookup.public(found[0]) else
            " One or more are on the internet." if any(map(name_lookup.public, found)) else "")


def _said(f: Mapping[str, str], name: str, old: str) -> str:
    """What else you should notice: another address than before, and a name of
    yours beside the `name` that was looked up or found."""
    return ((f" The address was {old} before." if old and old != f["address"] else "")
            + (f" The name here is still yours, {f['name']}."
               if f["name"] and name and name_key(f["name"]) != name_key(name) else ""))


def _name_of(f: dict[str, str], ip: str, old: str) -> Settled:
    """The page for an address: its name from reverse DNS, unless you typed one."""
    found, why = _look_up(lambda: name_lookup.name_of(ip, fresh=True))
    if found and (f["name"] in ("", f[FILLED]) or _ip(f["name"])):
        f = {**f, "name": found, FILLED: found}
        text = f"Reverse DNS names {ip} {found}, and that name leads back to it."
    elif found:
        text = f"Reverse DNS names {ip} {found}."
    else:
        text = f"The address is {ip}. " + (why or "DNS has no name for it that leads back to it.")
    text += _said(f, found or "", old) + ("" if f["name"] else " Enter a name.")
    return Settled(_marked(f), text=text, warn=bool(why) or not f["name"])


def _addresses_of(f: dict[str, str], known: str, old: str, same: bool, answered: bool) -> Settled:
    """The page for a hostname. `old` is the address that the last page showed.
    `answered`: you said that the form's address is right, whatever DNS says."""
    answer, why = _find(known)
    found = answer.addresses if answer else ()
    if not f["name"]:
        f = {**f, "name": known, FILLED: known}
    given, pick = f["address"], f["pick"]
    if pick and (same or pick in found):
        return Settled(f, ask=f"You picked {pick}, and Address says {given}.",
                       choices=_buttons((pick, given)), picks=list(dict.fromkeys((*found, pick))))
    f = {**f, "pick": ""}
    says = (f"DNS gives {' and '.join(found[:2])}{' and more' if len(found) > 2 else ''} for "
            f"{known}." if found else why)
    if given and given not in found and not (answered or (same and not found)):
        return Settled(f, ask=f"{says.rstrip('.')}, and Address says {given}.", choices=(
            _buttons((*found, given)) if found else
            [*_buttons((given,)), (known, "Enter another address")]))
    if not given and not found and same:    # nothing to replace the last page's
        given = old
    if not given and len(found) > 1:
        f |= {"address": "", "pick": old if old in found else ""}
        return Settled(_marked(f), picks=list(found), warn=bool(_internet(found)), text=(
            f"DNS gives several addresses for {known}. Pick one.{_internet(found)}"
            f"{_said(f, known, '')}"))
    f["address"] = given or "".join(found)
    if not f["address"]:
        again = " Try again, or enter" if answer is None else " Enter"
        return Settled(_marked(f), text=f"{why}{again} its IP address.", warn=True)
    text = (f"DNS gives {f['address']} for {known}." if f["address"] in found else
            f"{says} The address here is still {f['address']}.")
    internet = _internet((f["address"],))
    return Settled(_marked(f), text=text + internet + _said(f, known, old),
                   warn=bool(internet) or f["address"] not in found)
