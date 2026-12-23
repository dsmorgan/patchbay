"""A patchbay plugin to copy. It reads a made-up network controller
(made_up_server.py): its access points and switches, their ports and uplinks,
and the wireless clients.

Change it to read your own product. The contract, with every helper:
https://github.com/dsmorgan/patchbay/blob/main/docs/collectors.md
"""
from __future__ import annotations

import sqlite3

from patchbay import db
from patchbay.limits import poll_client
from patchbay.plugin_settings import Address, Secret, Switch, Text


class StarterCollector:
    name = "starter"
    kind = "controller"
    title = "Starter controller"
    contract_version = 3
    settings_fields = (
        Address("address", "Address", example="http://starter-server:8000"),
        Secret("token", "API token", help="Use a token that can only read."),
        Text("site", "Site", required=False, help="Leave it empty for every site."),
        Switch("clients", "Read wireless clients", default=True),
    )

    # --- reading ------------------------------------------------------------

    def _read(self, settings, *paths: str) -> list[list[dict]]:
        """The list at each path. GET only: patchbay never changes a device."""
        mine = settings.values_for(self.name)
        params = {"site": mine["site"]} if mine["site"] else None
        lists = []
        with poll_client(settings, self.name, timeout=20) as client:
            for path in paths:
                r = client.get(mine["address"].rstrip("/") + path, params=params,
                               headers={"Authorization": f"Bearer {mine['token']}"})
                r.raise_for_status()
                answer = r.json()
                # a 200 with an error in it is not an empty list
                if not isinstance(answer, list):
                    raise ValueError(f"{path} didn't answer with a list")
                lists.append(answer)
        return lists

    def _paths(self, settings) -> list[str]:
        """What a poll reads, which is what the connection test tries."""
        clients = settings.values_for(self.name)["clients"]
        return ["/api/devices", *(["/api/clients"] if clients else [])]

    def test_connection(self, settings) -> None:
        self._read(settings, *self._paths(settings))

    # --- writing ------------------------------------------------------------

    def collect(self, settings, conn: sqlite3.Connection) -> str:
        # read everything first, then write
        devices, *rest = self._read(settings, *self._paths(settings))
        clients = rest[0] if rest else None     # None: not read, so nothing changes

        db.save_raw(conn, source=self.name, endpoint="devices", payload=devices)
        ids = {d["name"]: db.upsert_device(
            conn, name=d["name"], source=self.name, role=d["role"],
            status="up" if d["up"] else "down", vendor="Example", model=d.get("model"),
            os=d.get("os"), mgmt_ip=d.get("ip")) for d in devices}
        # clients first: retire_clients looks only at access points that are still there
        self._write_clients(conn, clients)
        # after the devices are saved, and before this poll's links
        db.retire_devices(conn, source=self.name, keep=list(ids))

        for d in devices:
            # None: the answer says nothing about ports, so the stored ones stay.
            # An empty list says that the device has none, and they go
            ports = d.get("ports")
            for port in ports or []:
                mbps = port.get("speed_mbps")
                # what a controller last heard from a device that is down is stale
                live = d["up"]
                db.upsert_interface(
                    conn, device_id=ids[d["name"]], name=port["name"], source=self.name,
                    mac=port.get("mac"),
                    oper_status=("up" if port["up"] else "down") if live else None,
                    speed_bps=mbps * 1_000_000 if live and mbps and port["up"] else None)
            db.retire_interfaces(
                conn, source=self.name, device=d["name"], prefix="port",
                keep=None if ports is None else [p["name"] for p in ports])
            if uplink := d.get("uplink"):
                db.upsert_link(conn, a_device=d["name"], a_interface=uplink["port"],
                               b_device=uplink["neighbor"],
                               b_interface=uplink["neighbor_port"], source=self.name)

        found = "clients not read" if clients is None else f"{len(clients)} clients"
        return f"{len(devices)} devices, {found}"

    def _write_clients(self, conn: sqlite3.Connection, clients: list[dict] | None) -> None:
        if clients is None:
            return
        for c in clients:
            db.upsert_endpoint(conn, mac=c["mac"], source=self.name, ip=c.get("ip"),
                               hostname=c.get("hostname"), device=c["ap"],
                               interface=c.get("ssid"), vlan=c.get("vlan"))
        db.save_sightings(conn, source=self.name, kind="client",
                          rows=[(c["mac"], c.get("ip"), c.get("hostname")) for c in clients])
        # None if the clients come without the field: your VLANs stay as they are
        known = not clients or any("vlan" in c for c in clients)
        db.save_vlans(conn, source=self.name, rows=[
            (c["vlan"], c.get("ssid")) for c in clients if c.get("vlan")] if known else None)
        # A client that left the Wi-Fi leaves its access point too. An empty list
        # here says that no client is connected, and takes every client off its
        # access point. Pass None when you couldn't read them, and `keep or None`
        # if your API answers with an empty list when it fails
        db.retire_clients(conn, source=self.name, keep=[c["mac"] for c in clients])
