"""An example plugin that declares its settings (#644), written as someone
outside this repository would write it: only what docs/collectors.md
documents. `tests/test_plugin_settings.py` runs it against a made-up server.
"""
from __future__ import annotations

import sqlite3

from patchbay import db
from patchbay.limits import poll_client
from patchbay.plugin_settings import Address, Choice, Secret, Switch, Text


class ExampleIpam:
    """An address manager with one list of subnets."""
    name = "example-ipam"
    kind = "ipam"
    title = "Example IPAM"
    contract_version = 3
    settings_fields = (
        Address("address", "Address", example="https://ipam.example.net"),
        Secret("token", "API token", help="Create a read-only token in Example IPAM."),
        Text("tenant", "Tenant", required=False, help="Leave it empty for all of them."),
        Choice("family", "Addresses to read", options={"all": "IPv4 and IPv6", "v4": "IPv4 only"},
               default="all"),
        Switch("archived", "Read archived subnets too"),
    )

    def _subnets(self, settings) -> list[dict]:
        mine = settings.values_for(self.name)
        with poll_client(settings, self.name, timeout=20) as client:
            r = client.get(f"{mine['address'].rstrip('/')}/subnets",
                           headers={"X-Token": mine["token"]}, params={
                "tenant": mine["tenant"] or "", "family": mine["family"],
                "archived": "yes" if mine["archived"] else "no"})
            r.raise_for_status()
            subnets = r.json()
        if not isinstance(subnets, list):
            raise ValueError("the answer isn't a list")
        return subnets

    def test_connection(self, settings) -> None:
        self._subnets(settings)

    def collect(self, settings, conn: sqlite3.Connection) -> str:
        subnets = self._subnets(settings)
        db.save_raw(conn, source=self.name, endpoint="subnets", payload=subnets)
        for s in subnets:
            db.upsert_subnet(conn, cidr=s["cidr"], source=self.name,
                             description=s.get("description"))
        return f"{len(subnets)} subnets"
