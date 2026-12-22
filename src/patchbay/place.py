"""How a person reads where something is (#584).

An inferred unmanaged switch is stored as `unmanaged@sw1:1/0/8`, after the
port it hangs from, and a cable to it has no port of its own (`?`). That
name is the key that links, alerts, and silences match on, so it stays; what
a person reads says "unmanaged switch on sw1 1/0/8" instead."""

import re

# an unnamed controller switch is stored under its MAC: colons on both sides
_MAC_FEEDER = re.compile(r"((?:[0-9a-f]{2}:){5}[0-9a-f]{2}):(.*)", re.I)
PREFIX = "unmanaged@"
NO_PORT = ("", "?")


def unmanaged_label(name: str | None) -> str | None:
    """"unmanaged switch on sw1 1/0/8" for an inferred unmanaged switch's
    name, or None for any other name (a declared label reads as itself)."""
    if not name or not name.startswith(PREFIX):
        return None
    rest = name[len(PREFIX):]
    if m := _MAC_FEEDER.fullmatch(rest):
        feeder, port = m.groups()
    else:
        feeder, _, port = rest.partition(":")
    if not feeder:
        return None
    return f"unmanaged switch on {feeder} {port}".strip()


def device_label(name):
    """A device's name as a person reads it."""
    return unmanaged_label(name) or name


def place(device, port="") -> str:
    """A device and its port as one phrase: "sw1 1/0/8". An unmanaged
    switch's own port is unknown, so it reads "unmanaged switch on sw1 1/0/8"
    with no `?`; any other end keeps what it had."""
    port = port or ""
    label = unmanaged_label(device)
    if label is None:
        return f"{device} {port}".strip()
    return label if port in NO_PORT else f"{label} {port}"
