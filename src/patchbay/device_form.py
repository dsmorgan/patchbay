"""**Add a device**'s form (#673): which name and address it means.

The form can say an address twice: in **Hostname or IP address**, the main
field, and in **Address**. An SNMP credential, and maybe a login's password, go
to that address, so one left over from an earlier try must never be sent. One
rule covers every way to the engine, whoever posts the form (`settle`):

    Only a form whose fields agree is `ready`, and only a `ready` form may
    go to the engine. When they disagree, or when nobody has checked that they
    agree, nothing is sent, and the page asks which one to use.

The fields agree when the main field is an address and **Address** is the same
one, or when it is a hostname, **Name** is that name, and the page that you
submit already showed that name with its address (`looked`). An empty main
field says nothing: a neighbor's row has none.

`looked`, `filled_name`, and `filled_address` come back with the form: the main
field that the page answered, and the values that patchbay filled in for it. A
browser can send anything there. They only decide whether patchbay replaces a
value by itself or asks about it first, and what goes to the engine is always
what the form's own fields say.

A lookup sends a DNS query and nothing else (name_lookup).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

from . import name_lookup
from .dns_fallback import name_key
from .settings_store import ipaddress_text

MARKERS = ("looked", "filled_name", "filled_address")
MAIN, FIELDS, PICK = "main", "fields", "pick"     # the answers to `ask`
WANTED = "Enter a hostname, such as core1.example.net, or an IP address."
ASCII_ONLY = ("patchbay takes a hostname only in ASCII letters. For a name with other letters, "
              "enter its encoded form, which starts with xn--.")


@dataclass
class Settled:
    form: dict[str, str]
    ready: bool = False         # the name and the address can go to the engine
    error: str = ""             # a field that can't be used
    ask: str = ""               # what disagrees, and each answer: (`use`, its button)
    choices: list[tuple[str, str]] = field(default_factory=list)
    text: str = ""              # what the lookup found
    warn: bool = False
    picks: list[str] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        """Whether you only have to check the form and add the device."""
        return bool(self.text and self.form["name"] and self.form["address"]) and not self.ask


def _ip(text: str) -> str | None:
    return ipaddress_text(text.strip("[]"))


def _same(a: str, b: str) -> bool:
    """Whether two main fields are one name or one address."""
    return (_ip(a) or name_key(a)) == (_ip(b) or name_key(b))


def _same_name(a: str, b: str) -> bool:
    """One name, or one of them without its domain."""
    a, b = name_key(a), name_key(b)
    return a == b or a == b.partition(".")[0] or b == a.partition(".")[0]


def _at(name: str, address: str) -> str:
    return f"{name} at {address}" if name and address else name or address


def _unusable(text: str) -> str:
    return WANTED if text.isascii() else ASCII_ONLY


def settle(posted: Mapping[str, str]) -> Settled:
    """What the posted form means: see the rule above. `do=lookup` asks for a
    look at DNS, and `use` answers an earlier `ask`: neither is ever `ready`,
    so you see the result before anything is sent."""
    f = {**{k: "" for k in ("host", "name", "address", "pick", *MARKERS)}, **posted}
    use, looking = f.pop("use", ""), f.pop("do", "") == "lookup"
    looking = looking or use in (MAIN, FIELDS, PICK)
    if _ip(f["address"]):
        f["address"] = _ip(f["address"])
    asked = Settled(f)          # an `ask` shows the form as you left it

    if use == FIELDS:
        host = f["address"] if _ip(f["address"]) else "" if f["address"] else f["name"]
        f = {**f, "host": host, "pick": "", "filled_name": "", "filled_address": "",
             "looked": host if _ip(host) else ""}
    elif use == PICK:
        f = {**f, "address": f["pick"], "filled_address": f["pick"]}
        if not f["host"]:
            f = {**f, "host": f["pick"], "looked": f["pick"]}
    elif use == MAIN:
        keep = _ip(f["host"]) and not _ip(f["name"]) and f["name"] != f["filled_name"]
        f = {**f, "name": f["name"] if keep else "", "address": "", "pick": "",
             **{m: "" for m in MARKERS}}

    # you emptied the main field: the form is about what Name says now
    host = f["host"] or (f["looked"] and (f["name"] or f["address"]))
    was = _at(f["name"], f["address"])
    if f["looked"] and not _same(host, f["looked"]):
        # another device: what patchbay filled in, or you picked, was for the last one
        for k in ("name", "address"):
            if f[k] and f[k] == f[f"filled_{k}"]:
                f = {**f, k: ""}
        f = {**f, "pick": "", **{m: "" for m in MARKERS}}

    if pick := f["pick"]:
        if not _ip(f["address"]) or f["address"] == f["filled_address"]:
            f = {**f, "address": pick, "filled_address": pick}
        elif f["address"] != pick:
            asked.ask = f"You picked {pick}, and Address says {f['address']}."
            asked.choices = [(PICK, f"Use {pick}"), (FIELDS, f"Use {f['address']}")]
            return asked
    name, address = f["name"], f["address"]
    if name and not name.isascii():
        return Settled(f, error=ASCII_ONLY)

    if not host:
        if address and not _ip(address):
            known = name_lookup.hostname(address)
            if known is None:
                return Settled(f, error=(
                    "Address takes an IPv4 or IPv6 address, or a hostname that DNS knows."
                    if address.isascii() else ASCII_ONLY))
            if name and not _same_name(name, known):
                return _address_of(f, known)
            host, f = known, {**f, "address": ""}
        elif name and address and not looking:
            return Settled(f, ready=True)
        elif not name and not address:
            return Settled(f, error=WANTED)
        else:
            host = name if name and (name_lookup.hostname(name) or not address) else address
        name, address = f["name"], f["address"]
    f = {**f, "host": host}

    def ask(text: str, main: str) -> Settled:
        asked.ask, asked.choices = text, [(MAIN, main), (FIELDS, f"Use {was}")]
        asked.form = {**asked.form, "host": host}
        return asked

    if ip := _ip(host):
        if address and address != ip:
            return ask(f"Hostname or IP address says {ip}, and Address says {address}.",
                       f"Use {ip}")
        if _ip(name) and _ip(name) != ip:
            # an address as the name can only be this one: there is no other to keep
            asked.ask = f"Hostname or IP address says {ip}, and Name says {name}."
            asked.choices = [(MAIN, f"Use {ip}")]
            return asked
        f = {**f, "host": ip, "looked": ip, "address": ip, "filled_address": ip}
        return Settled(f, ready=True) if name and not looking else _name_of(f, ip)

    known = name_lookup.hostname(host)
    if known is None:
        return Settled(f, error=_unusable(host))
    if name and not _same_name(name, known):
        return ask(f"Hostname or IP address says {known}, and Name says {name}.", f"Use {known}")
    if address and not _ip(address):
        other = name_lookup.hostname(address)
        if other is None or not _same_name(other, known):
            return ask(f"Hostname or IP address says {known}, and Address says {address}.",
                       f"Use {known}")
        address = ""
    if name and address and f["looked"] and not looking:
        return Settled(f, ready=True)
    if not name:
        f = {**f, "name": known, "filled_name": known}
    return _addresses_of({**f, "address": address}, known, ask)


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


def _name_of(f: dict[str, str], ip: str) -> Settled:
    """The form for an address: its name from reverse DNS, unless you typed one."""
    found, why = _look_up(lambda: name_lookup.name_of(ip, fresh=True))
    name = f["name"] if f["name"] != f["filled_name"] else ""
    if found and not name:
        f = {**f, "name": found, "filled_name": found}
        text = f"Reverse DNS names {ip} {found}, and that name leads back to it."
    elif found:
        text = (f"Reverse DNS names {ip} {found}." if _same_name(found, name) else
                f"Reverse DNS names {ip} {found}. The name here is still yours, {name}.")
    elif f["name"]:
        text = f"The address is {ip}. " + (why or "DNS has no name for it that leads back to it.")
    else:
        text = (why or f"DNS has no name for {ip} that leads back to it.") + " Enter a name."
    return Settled(f, text=text, warn=bool(why) or not f["name"])


def _addresses_of(f: dict[str, str], name: str, ask: Any) -> Settled:
    """The form for a hostname. An address that you typed stays only while
    nothing else was looked up since, or when DNS gives it too."""
    answer, why = _find(name)
    found = answer.addresses if answer else ()
    # yours: you typed it, or picked it from the last answer
    yours = f["address"] != f["filled_address"] or f["address"] == f["pick"]
    typed = f["address"] if yours else ""
    seen = bool(f["looked"])        # the page showed this address with this name
    f = {**f, "looked": f["host"]}
    if typed and typed not in found and (found or not seen):
        says = (f"DNS gives {' and '.join(found[:2])}{' and more' if len(found) > 2 else ''} for "
                f"{name}" if found else why.rstrip("."))
        return ask(f"{says}, and Address says {typed}.",
                   f"Use {found[0]}" if len(found) == 1 else
                   "Pick one of DNS's" if found else f"Enter another address for {name}")
    if typed:
        text = (f"DNS gives {typed} for {name}." if found else
                f"{why} The address here is still yours, {typed}.")
        return Settled(f, text=text + _internet((typed,) if found else ()), warn=not found)
    if len(found) == 1:
        f = {**f, "address": found[0], "filled_address": found[0]}
        internet = _internet(found)
        return Settled(f, text=f"DNS gives {found[0]} for {name}.{internet}", warn=bool(internet))
    if answer is None and f["address"]:     # the last answer stands
        return Settled(f, text=f"{why} The address here is from an earlier lookup.", warn=True)
    f = {**f, "address": "", "filled_address": "", "pick": ""}
    if found:
        return Settled(f, text=f"DNS gives several addresses for {name}. Pick one.{_internet(found)}",
                       picks=list(found), warn=bool(_internet(found)))
    again = " Try again, or enter" if answer is None else " Enter"
    return Settled(f, text=f"{why}{again} its IP address.", warn=True)


def _address_of(f: dict[str, str], known: str) -> Settled:
    """The form for a hostname in **Address** with another name in **Name**:
    that name stays, and the address becomes the hostname's."""
    answer, why = _find(known)
    found = answer.addresses if answer else ()
    if len(found) == 1:
        f = {**f, "host": found[0], "looked": found[0], "address": found[0],
             "filled_address": found[0]}
        return Settled(f, text=f"DNS gives {found[0]} for {known}.{_internet(found)}",
                       warn=bool(_internet(found)))
    if found:
        return Settled(f, text=f"DNS gives several addresses for {known}. Pick one."
                               f"{_internet(found)}", picks=list(found))
    return Settled(f, text=f"{why} Address takes an IP address: enter it.", warn=True)


def seeded(f: Mapping[str, str]) -> dict[str, str]:
    """The form of a refused add, for the page that shows it again. A
    neighbor's row has no main field: its address goes there, marked as filled
    in, so a corrected address in the main field replaces it."""
    address = _ip(f.get("address", ""))
    if f.get("host") or not address:
        return dict(f)
    return {**f, "host": address, "looked": address, "filled_address": address}
