"""phpIPAM collector: subnets, VLANs, and curated address records.

Auth: static app token ("SSL with app token" app), sent as a `token` header.
phpIPAM is the naming layer — its addresses become endpoint hostname/IP
records keyed by MAC where one is recorded.
"""

from __future__ import annotations

import re
import sqlite3
from typing import Any

import httpx

from ..config import Settings
from .. import db, limits, source_kinds
from ..sources import SOURCES
from ..words import counted
from . import register

NAME = "phpipam"


def _mac(stored: str | None) -> str | None:
    """A MAC in patchbay's form, lowercase with colons (#281): phpIPAM keeps
    what was typed, and takes 12 hex digits with colons, hyphens, and dots
    anywhere. Anything else stays as it is, and so does a placeholder (all
    zeros), which is no adapter's."""
    from ..normalize import real_mac

    text = (stored or "").strip()
    digits = re.sub("[:.-]", "", text)
    if re.fullmatch("[0-9A-Fa-f]{12}", digits) and (m := real_mac(digits)):
        return ":".join(m[i:i + 2] for i in range(0, 12, 2))
    return text or None


def get(client: httpx.Client, settings: Settings, path: str) -> Any:
    """The data of one phpIPAM API path, [] for its "no results"."""
    url = f"{settings.ipam_url.rstrip('/')}/{settings.ipam_app_id}/{path.lstrip('/')}"
    r = client.get(url, headers={"token": settings.ipam_token})
    if r.status_code == 404:  # phpIPAM's "no results", not an error
        return []
    r.raise_for_status()
    body = r.json()
    if not body.get("success"):
        raise RuntimeError(f"phpIPAM {path}: {body.get('message', 'unknown error')}")
    return body.get("data") or []


def fetch_addresses(client: httpx.Client, settings: Settings,
                    subnets: list[dict]) -> list[tuple[dict, list]]:
    """Each subnet in `subnets` that can hold addresses, with its addresses."""
    return [(s, get(client, settings, f"subnets/{s['id']}/addresses/"))
            for s in subnets if s.get("subnet") and s.get("isFolder") != "1"]


class PhpIpamCollector:
    name = NAME
    kind = source_kinds.IPAM
    title = SOURCES[NAME].title

    def configured(self, settings: Settings) -> bool:
        return bool(settings.ipam_url and settings.ipam_app_id and settings.ipam_token)

    def collect(self, settings: Settings, conn: sqlite3.Connection) -> str:
        n_subnets = n_vlans = n_addrs = 0
        # fetch everything before the first write: the caller's transaction
        # holds SQLite's write lock from then until it commits (#109), and
        # a timeout on subnet 40 of 50 must not leave a gutted address book
        with limits.poll_client(settings, NAME, timeout=15) as client:
            vlans = get(client, settings, "vlan/")
            subnets = get(client, settings, "subnets/")
            fetched = fetch_addresses(client, settings, subnets)

        # the write phase: no network I/O from here on
        db.save_raw(conn, source=NAME, endpoint="vlan/", payload=vlans)
        for v in vlans:
            vid = int(v.get("number") or 0)
            if vid:
                conn.execute(
                    "INSERT INTO vlans (vid, name, source, last_seen) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(vid) DO UPDATE SET name=excluded.name, last_seen=excluded.last_seen",
                    (vid, v.get("name"), NAME, db.now()),
                )
                n_vlans += 1
        # prune VLANs deleted from IPAM: this collector's rows only, and
        # never one a device still claims — IPAM dropping its record of a
        # real VLAN just demotes it to "no subnet documented in IPAM".
        # Guarded on a non-empty listing: a failed or empty answer keeps
        # last good data, same as the address book below.
        if vlans:
            seen_vids = [int(v.get("number") or 0) for v in vlans
                         if v.get("number")]
            conn.execute(
                "DELETE FROM vlans WHERE source = ? "
                f"AND vid NOT IN ({','.join('?' * len(seen_vids))}) "
                "AND vid NOT IN (SELECT vid FROM device_vlans) "
                "AND vid NOT IN (SELECT vid FROM port_vlans) "
                "AND vid NOT IN (SELECT vid FROM vnic_vlans)",
                (NAME, *seen_vids))

        db.save_raw(conn, source=NAME, endpoint="subnets/", payload=subnets)
        vlan_by_internal_id = {str(v["vlanId"]): int(v["number"]) for v in vlans if v.get("vlanId")}
        if not fetched:
            # a 404 or success-with-no-data listing is not "IPAM says
            # empty" — keep the last good address book
            return "phpipam returned no subnets; kept previous data"
        conn.execute("DELETE FROM ipam_addresses")  # full refresh: IPAM is the master here
        # migration guard (no-op once clean): rows this collector wrote
        # as full endpoints under the old behavior are documentation
        # wearing an observation's timestamps — drop them; real
        # observers re-create the live ones within a poll
        conn.execute("DELETE FROM endpoints WHERE source = ?", (NAME,))
        seen_cidrs: list[str] = []
        for s, addrs in fetched:
            cidr = f"{s['subnet']}/{s['mask']}"
            seen_cidrs.append(cidr)
            db.upsert_subnet(
                conn, cidr=cidr, source=NAME,
                description=s.get("description"),
                vlan=vlan_by_internal_id.get(str(s.get("vlanId"))),
            )
            n_subnets += 1
            for a in addrs:
                if not a.get("ip"):
                    continue
                # every documented address feeds the drift report...
                state = {"1": "offline", "2": "used", "3": "reserved", "4": "dhcp"}.get(
                    str(a.get("tag") or ""), None)
                conn.execute(
                    "INSERT OR REPLACE INTO ipam_addresses "
                    "(ip, hostname, mac, subnet_cidr, description, state, last_seen, "
                    " ipam_id, ipam_subnet_id, ipam_section_id) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (a["ip"], a.get("hostname") or None,
                     _mac(a.get("mac")),
                     cidr, a.get("description") or None, state, db.now(),
                     a.get("id"), s.get("id"), s.get("sectionId")),
                )
                n_addrs += 1
        # ...and IPAM lends a *name* to endpoints some real observer
        # (ARP, FDB, the controller) already saw. Documentation
        # contributes identity, never liveness: writing whole endpoint
        # rows here re-stamped last_seen every poll, so documented-but-
        # gone hosts never aged out and stale device attribution never
        # cleared. A lent name is marked and lent afresh every poll
        # (#215): lent once and kept, it outlived a rename or removal in
        # IPAM and an address change, and pages and find showed it for
        # good. A name an observer reports clears the mark
        # (upsert_endpoint), so IPAM never replaces it.
        conn.execute("UPDATE endpoints SET hostname = NULL, hostname_lent = 0 "
                     "WHERE hostname_lent = 1")
        # The exact address is the stronger match — one NIC can carry
        # several documented addresses (a trunked storage box with a
        # VLAN interface per network), and matching by MAC alone handed
        # the wrong row's name to whichever address came first — so it
        # goes first; MAC only fills what is left.
        conn.execute(
            "UPDATE endpoints SET hostname_lent = 1, hostname = ("
            "  SELECT a.hostname FROM ipam_addresses a "
            "  WHERE a.ip = endpoints.ip AND a.hostname IS NOT NULL) "
            "WHERE hostname IS NULL AND ip IN "
            "  (SELECT ip FROM ipam_addresses WHERE hostname IS NOT NULL)")
        conn.execute(
            "UPDATE endpoints SET hostname_lent = 1, hostname = ("
            "  SELECT a.hostname FROM ipam_addresses a "
            "  WHERE a.mac = endpoints.mac AND a.hostname IS NOT NULL "
            "  ORDER BY a.ip LIMIT 1) "
            "WHERE hostname IS NULL AND mac IN "
            "  (SELECT mac FROM ipam_addresses "
            "   WHERE mac IS NOT NULL AND hostname IS NOT NULL)")
        # Retire subnets phpIPAM no longer documents. The address book
        # above gets a full refresh, but subnets were upsert-only, so one
        # deleted in phpIPAM stayed on the VLAN pages and in drift for
        # good. Guarded on a non-empty listing, like every other prune: an
        # IPAM hiccup returning zero subnets must not wipe the table.
        # phpIPAM is the only writer of `subnets`, so scoping by source is
        # both safe and complete. `vlans` gets no such prune -- three
        # collectors write it and the conflict clause doesn't update
        # `source`, so the column can't say who owns a row.
        if seen_cidrs:
            q = ",".join("?" * len(seen_cidrs))
            conn.execute(
                f"DELETE FROM subnets WHERE source = ? AND cidr NOT IN ({q})",
                (NAME, *seen_cidrs))
        return (f"{counted(n_subnets, 'subnet')}, {counted(n_vlans, 'vlan')}, "
                f"{counted(n_addrs, 'address', 'addresses')}")


register(PhpIpamCollector())
