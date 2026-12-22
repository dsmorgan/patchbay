"""Words that pages, the snapshot, and poll lines share."""
from __future__ import annotations

# a device role as a person reads it; a role not listed reads as it is
ROLE_NAME = {"ap": "access point", "vm": "virtual machine",
             "unmanaged-switch": "unmanaged switch"}


def role_label(role: str | None) -> str:
    return ROLE_NAME.get(role, role) if role else "unknown role"


def counted(n: int, noun: str, plural: str | None = None) -> str:
    """"1 port", "2 ports"."""
    return f"{n} {noun if n == 1 else plural or noun + 's'}"
