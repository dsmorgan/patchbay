"""LibreNMS pins (#307, #309): the words, the saved state, and the
operator's choices, for the pages that show them.

LibreNMS resolves each device's hostname for every check unless the device
has an IP override (`overwrite_ip`). patchbay pins each device to its DNS
address so a DNS outage doesn't mark every device down. This module holds
what every page and the MCP server read about that: the mode, each device's
status, which overrides patchbay wrote (so one it didn't write stays the
operator's), the devices marked Don't pin, and whether LibreNMS refused
patchbay's writes.

It sends nothing anywhere. The writes are in pin_ips.py, which only the
poll's pin step, `patchbay pin-ips`, and the Ops Sync requests import
(tests/test_read_only.py).
"""

from __future__ import annotations

import ipaddress
import json
import sqlite3
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from . import db

# the setting librenms_pin_ips, Settings > Polling
ONCE, FOLLOW, OFF = "once", "follow", "off"
MODES = (ONCE, FOLLOW, OFF)
DEFAULT_MODE = ONCE
WRITING = (ONCE, FOLLOW)

# each device's status, as Ops shows it
PINNED = "pinned"
PINNED_NOW = "pinned this poll"
NOT_PINNED = "not pinned"
DIFFERS = "differs from DNS"
NO_DNS = "no DNS answer"
DONT_PIN = "don't pin"
REFUSED = "write refused"
FAILED = "write failed"
BY_ADDRESS = "monitored by address"
# a problem, not a status: a device can have it beside any status
DNS_IPAM = "DNS and IPAM disagree"

# the statuses Drift lists one by one, for a device not marked Don't pin. A
# refused write is one entry for LibreNMS's refusal instead (refusal_entry)
TO_FIX = (DIFFERS, NO_DNS, FAILED)

# who set a device's override
PATCHBAY, OPERATOR = "patchbay", "operator"

# LibreNMS refused a write (401, 403): when, and with what. patchbay sends no
# automatic write for RETRY_S after it; a Sync from Ops or pin-ips --apply
# tries at once.
REFUSAL_KEY = "librenms_pin_refused"
RETRY_S = 24 * 3600


def mode_of(value: Any) -> str:
    """The setting's value as a mode. A settings file from a build of #307
    holds true or false."""
    if value is True:
        return ONCE
    if value is False:
        return OFF
    if isinstance(value, str) and value in MODES:
        return value
    raise ValueError("must be once, follow, or off")


def sort_key(ip: str) -> tuple[int, int]:
    a = ipaddress.ip_address(ip)
    return a.version, int(a)


# --- ownership and Don't pin -------------------------------------------------

@dataclass(frozen=True)
class Owned:
    """What patchbay keeps for one LibreNMS device: the override it wrote or
    adopted (None: none), and whether the operator marked it Don't pin."""
    ip: str | None
    dont_pin: bool


def owned(conn: sqlite3.Connection) -> dict[int, Owned]:
    return {r[0]: Owned(r[1], bool(r[2])) for r in conn.execute(
        "SELECT device_id, pinned_ip, dont_pin FROM librenms_pins")}


def dont_pin(conn: sqlite3.Connection, device_id: int | None) -> bool:
    """Read now, just before a write: the switch can change during a poll."""
    if device_id is None:
        return False
    row = conn.execute("SELECT dont_pin FROM librenms_pins WHERE device_id = ?",
                       (device_id,)).fetchone()
    return bool(row and row[0])


def record(conn: sqlite3.Connection, device_id: int, hostname: str, ip: str) -> None:
    """patchbay wrote, or adopted, `ip` as the device's override."""
    conn.execute(
        "INSERT INTO librenms_pins (device_id, hostname, pinned_ip, pinned_at) "
        "VALUES (?, ?, ?, ?) ON CONFLICT(device_id) DO UPDATE SET "
        "hostname = excluded.hostname, pinned_ip = excluded.pinned_ip, "
        "pinned_at = excluded.pinned_at", (device_id, hostname, ip, db.now()))


def disown(conn: sqlite3.Connection, device_id: int) -> None:
    """The override that the device gets now isn't a pin to its DNS address:
    `follow` doesn't move it."""
    conn.execute("UPDATE librenms_pins SET pinned_ip = NULL WHERE device_id = ?", (device_id,))


def set_dont_pin(conn: sqlite3.Connection, device_id: int, hostname: str, on: bool) -> None:
    conn.execute(
        "INSERT INTO librenms_pins (device_id, hostname, dont_pin) VALUES (?, ?, ?) "
        "ON CONFLICT(device_id) DO UPDATE SET dont_pin = excluded.dont_pin",
        (device_id, hostname, int(on)))
    # the list on Ops says so before the next poll
    state = db.pin_state(conn)
    if state is not None:
        for d in state["devices"]:
            if d.get("device_id") == device_id:
                d["dont_pin"] = on
                if on:
                    d["status"], d["note"] = DONT_PIN, ""
                elif d.get("status") == DONT_PIN:
                    d["status"], d["note"] = "", "the next poll checks it"
        db.set_state(conn, db.PIN_STATE_KEY, json.dumps(state))


# --- LibreNMS refusing the writes -------------------------------------------------

def refusal(conn: sqlite3.Connection) -> dict | None:
    """When LibreNMS last refused a write, while it hasn't accepted one since."""
    raw = db.get_state(conn, REFUSAL_KEY)
    try:
        r = json.loads(raw) if raw else None
    except ValueError:
        return None
    return r if isinstance(r, dict) and isinstance(r.get("at"), (int, float)) else None


def paused(ref: Mapping | None, now: float) -> bool:
    return ref is not None and now - ref["at"] < RETRY_S


def note_refusal(conn: sqlite3.Connection, status: int | None, why: str) -> None:
    db.set_state(conn, REFUSAL_KEY, json.dumps({"at": db.now(), "status": status, "why": why}))


def clear_refusal(conn: sqlite3.Connection) -> None:
    conn.execute("DELETE FROM app_state WHERE key = ?", (REFUSAL_KEY,))


# --- what to fix --------------------------------------------------------------------

REFUSAL_FIX = ("Give the LibreNMS API token's user the right to edit devices, then "
               "press Sync all on Ops, or set Pin LibreNMS devices to their DNS addresses "
               "to off on Settings.")


def refusal_entry(ref: Mapping | None, devices: Iterable[Mapping[str, Any]]) -> dict | None:
    """The one Drift entry for LibreNMS refusing patchbay's writes: while a
    refusal stands and a device still waits for its pin. It goes when a
    write succeeds, when nothing waits any more, or with the mode off."""
    waiting = sorted(str(d.get("hostname")) for d in devices
                     if d.get("status") == REFUSED and not d.get("dont_pin"))
    if ref is None or not waiting:
        return None
    status = ref.get("status")
    return {"status": status if isinstance(status, int) else None, "at": ref["at"],
            "retry_at": ref["at"] + RETRY_S, "waiting": waiting,
            "reason": "LibreNMS refused patchbay's write"
                      + (f" (HTTP {status})" if isinstance(status, int) else "")
                      + ": its API token may not edit devices",
            "fix": REFUSAL_FIX}


def to_fix(device: Mapping[str, Any]) -> list[dict]:
    """A device's problems for Drift, each with why: its pin differs from
    DNS and nothing changes it by itself, DNS has no answer, LibreNMS failed
    the write, or DNS and IPAM give different addresses. A write LibreNMS
    refused isn't one: refusal_entry says it once for every device."""
    out = []
    status = device.get("status")
    if status in TO_FIX and not device.get("dont_pin"):
        out.append({"problem": status, "reason": device.get("note") or ""})
    dns, ipam = set(device.get("dns") or ()), set(device.get("ipam") or ())
    if dns and ipam and not dns & ipam:
        out.append({"problem": DNS_IPAM, "reason":
                    f"DNS gives {', '.join(sorted(dns, key=sort_key))}; IPAM records "
                    f"{', '.join(sorted(ipam, key=sort_key))}"})
    return [{"hostname": device.get("hostname"), **p,
             "dns": list(device.get("dns") or ()),
             "ipam": None if device.get("ipam") is None else list(device["ipam"]),
             "override": device.get("override"), "owner": device.get("owner")}
            for p in out]


def fix_list(devices: Iterable[Mapping[str, Any]]) -> list[dict]:
    return [p for d in devices for p in to_fix(d)]


def can_sync(device: Mapping[str, Any], *, replace_operator: bool = False) -> bool:
    """Whether a Sync writes this device: it has a DNS address that its
    override doesn't match, and isn't marked Don't pin. Sync all leaves an
    operator's override alone; the device's own Sync replaces it."""
    target = device.get("target")
    return bool(target and device.get("device_id") is not None
                and not device.get("dont_pin") and device.get("status") != BY_ADDRESS
                and device.get("override") != target
                and (replace_operator or device.get("owner") != OPERATOR))


def update_state(conn: sqlite3.Connection, devices: Iterable[Mapping[str, Any]]) -> None:
    """Put these devices, by device_id, in the saved list, after a Sync or
    pin-ips --apply wrote them: Ops shows them pinned before the next poll."""
    state = db.pin_state(conn)
    if state is None:
        return
    fresh = {d["device_id"]: dict(d) for d in devices if d.get("device_id") is not None}
    state["devices"] = [fresh.get(d.get("device_id"), d) for d in state["devices"]]
    db.set_state(conn, db.PIN_STATE_KEY, json.dumps(state))
