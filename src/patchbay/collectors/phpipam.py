"""phpIPAM collector: subnets, VLANs, and curated address records.

Auth: static app token ("SSL with app token" app), sent as a `token` header.
phpIPAM is the naming layer — its addresses become endpoint hostname/IP
records keyed by MAC where one is recorded.
"""

from __future__ import annotations

import sqlite3
from typing import Any

import httpx

from ..config import Settings
from .. import db, limits, source_kinds
from ..sources import SOURCES
from ..words import counted
from . import register

NAME = "phpipam"
# phpIPAM's address tags
STATES = {"1": "offline", "2": "used", "3": "reserved", "4": "dhcp"}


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
        # fetch everything before the first write: the caller's transaction
        # holds SQLite's write lock from then until it commits (#109), and
        # a timeout on subnet 40 of 50 must not leave a gutted address book
        with limits.poll_client(settings, NAME, timeout=15) as client:
            vlans = get(client, settings, "vlan/")
            subnets = get(client, settings, "subnets/")
            fetched = fetch_addresses(client, settings, subnets)

        # the write phase: no network I/O from here on
        db.save_raw(conn, source=NAME, endpoint="vlan/", payload=vlans)
        numbered = [(vid, v.get("name")) for v in vlans if (vid := int(v.get("number") or 0))]
        n_vlans = len(numbered)
        # a failed or empty answer keeps the last good data, same as the
        # address book below. A VLAN that a device still has outlives its
        # record in IPAM: it's then "no subnet documented in IPAM"
        db.save_vlans(conn, source=NAME, rows=numbered if vlans else None)

        db.save_raw(conn, source=NAME, endpoint="subnets/", payload=subnets)
        vlan_by_internal_id = {str(v["vlanId"]): int(v["number"]) for v in vlans if v.get("vlanId")}
        if not fetched:
            # a 404 or success-with-no-data listing is not "IPAM says
            # empty" — keep the last good address book
            return "phpipam returned no subnets; kept previous data"
        # migration guard (no-op once clean): rows this collector wrote
        # as full endpoints under the old behavior are documentation
        # wearing an observation's timestamps — drop them; real
        # observers re-create the live ones within a poll
        conn.execute("DELETE FROM endpoints WHERE source = ?", (NAME,))
        # a subnet that phpIPAM no longer documents goes with this
        n_subnets = db.save_subnets(conn, source=NAME, rows=[
            {"cidr": f"{s['subnet']}/{s['mask']}", "description": s.get("description"),
             "vlan": vlan_by_internal_id.get(str(s.get("vlanId")))} for s, _ in fetched])
        # every documented address feeds the drift report, and lends its name to
        # a client that no other source names. IPAM is the master here: the
        # whole book is replaced
        addresses = [
            {"ip": a["ip"], "hostname": a.get("hostname"), "mac": a.get("mac"),
             "subnet": f"{s['subnet']}/{s['mask']}", "description": a.get("description"),
             "state": STATES.get(str(a.get("tag") or "")), "ipam_id": a.get("id"),
             "ipam_subnet_id": s.get("id"), "ipam_section_id": s.get("sectionId")}
            for s, addrs in fetched for a in addrs if a.get("ip")]
        db.save_ipam_addresses(conn, source=NAME, rows=addresses)
        n_addrs = len(addresses)
        return (f"{counted(n_subnets, 'subnet')}, {counted(n_vlans, 'vlan')}, "
                f"{counted(n_addrs, 'address', 'addresses')}")


register(PhpIpamCollector())
