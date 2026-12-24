"""Shortcuts to Settings from the pages where you notice what's wrong (ADR-0005,
build step 4).

A shortcut is only a link, {"text", "href"}. It opens an entry on Settings, or
the editor for a new one with the port or name you were looking at filled in
(`settings_view.asked` reads the link). Nothing here saves anything.

A page offers one only where the setting would change what patchbay shows
there. The rules below are normalize's and the maps': a cable that a device
reports wins over one you add, and another name for a device doesn't merge two
devices that sources report.
"""

from __future__ import annotations

import ipaddress
import sqlite3
from operator import eq
from typing import Any, Mapping
from urllib.parse import quote, urlencode

from . import chosen_roles, link_sources, settings_store as store
from .device_view import TOPO_ROLES
from .link_sources import NOT_CABLE
from .normalize import NETWORK_ROLES, canonical_name, declared_name_resolver, unmanaged_feeds
from .ports import port_kind
from .routed import rail_names
from .settings_nav import setting_section
from .settings_view import row_ids

Port = tuple[str, str]
Link = dict[str, str]

SAME_DEVICE = "Same device as…"


def for_page(conn: sqlite3.Connection, env: Mapping[str, str]) -> Shortcuts | None:
    """The shortcuts for a live page, or None while Settings can't be edited:
    unreadable settings, or a first start that its settings file blocks."""
    try:
        stored = store.read(conn)
        if not stored.seeded:
            store.site_file(env)
        return Shortcuts(conn, store.effective(stored, env)[0])
    except (sqlite3.Error, store.DeclarationReadError, store.BadSettings):
        return None


def _new(text: str, setting: str, **inputs: str) -> Link:
    filled = {name.replace("__", "."): v for name, v in inputs.items()}
    return {"text": text, "href": _page(setting) + urlencode({"add": setting, **filled})}


def _entry(text: str, setting: str, rid: str) -> Link:
    return {"text": text, "href": _page(setting) + urlencode({"show": setting, "entry": rid})}


def _page(setting: str) -> str:
    """The Settings section that has the setting (#447), ready for a query."""
    return f"/settings/{setting_section(setting).slug}?"


def _at(text: str) -> Port:
    device, _, port = text.partition(":")
    return device, port or "?"


def _same(a: Port, b: Port) -> bool:
    """Whether two cable ends can be one: an unknown port fits any."""
    return a[0] == b[0] and (a[1] == b[1] or not {a[1], b[1]}.isdisjoint(("?", "")))


def _has_entry_form(port: Port) -> bool:
    """Whether an entry can name this port: it is stored as device:interface."""
    return port[1] not in ("?", "") and ":" not in port[0]


class Shortcuts:
    def __init__(self, conn: sqlite3.Connection, doc: Mapping[str, Any]) -> None:
        self._conn = conn
        self._observed = link_sources.read(conn).observed
        self._roles = dict(conn.execute("SELECT name, role FROM devices"))
        self._feeds = unmanaged_feeds(conn)
        own = declared_name_resolver(conn)

        def each(setting: str):
            entries = doc.get(setting, [])
            return zip(row_ids(setting, entries), entries)

        def resolved(text: str) -> Port:
            device, port = _at(text)
            return own(device), port

        self._cables = [(rid, resolved(e["from"]), resolved(e["to"])) for rid, e in each("cables")]
        self._unmanaged = {resolved(e["port"]): rid for rid, e in each("unmanaged_switches")}
        self._filters = {resolved(e["port"]): rid for rid, e in each("vlan_filters")}
        # these two need a device's own name, so nothing resolves it
        self._capacities = {_at(e["port"]): rid for rid, e in each("capacities")}
        self._landings = {_at(e["port"]): rid for rid, e in each("internet") if "port" in e}
        self._providers = {e["provider"]: rid for rid, e in each("internet")}
        self._components = {(own(e["component"]), own(e["part_of"])): rid
                            for rid, e in each("components")}
        # by either name, the other name first: the maps follow one alias, not two
        self._aliases = {canonical_name(e[f]): rid for f in ("device", "name")
                         for rid, e in each("aliases")}
        role_of = chosen_roles.resolver(conn)
        self._chosen = {role_of(e["device"]): rid for rid, e in each("device_roles")}
        self._same_box = chosen_roles.same_box(conn)
        self._order = {e["network"].strip().lower(): rid for rid, e in each("routed_order")}

    # --- one thing at a time ---

    def cable(self, a: Port, b: Port) -> Link | None:
        """The entry that a cable on a page comes from."""
        rid = next((rid for same in (eq, _same) for rid, x, y in self._cables
                    if (same(x, a) and same(y, b)) or (same(x, b) and same(y, a))), None)
        return _entry("Change the cable", "cables", rid) if rid else None

    def same_device(self, name: str) -> Link | None:
        """For a name that is no device: sources report it, and patchbay can't
        tell whose it is. If an entry already has it, as the other name or as
        a device that isn't there, that entry is the one to fix."""
        if name in self._roles:
            return None
        if rid := self._aliases.get(canonical_name(name)):
            return _entry("Change on Settings", "aliases", rid)
        return _new(SAME_DEVICE, "aliases", name=name)

    def role(self, name: str) -> Link | None:
        """For a device's role (#697): choose one, or change the choice. An inferred
        switch is patchbay's own guess, and has no other. For the second record of a
        device that is on the map already, the link is to the first."""
        if self._roles.get(name) == "unmanaged-switch":
            return None
        if rid := self._chosen.get(name):
            return _entry("Change its role", "device_roles", rid)
        if self._roles.get(name) not in NETWORK_ROLES and (other := self._same_box(name)):
            return {"text": f"Same device as {other}", "href": f"/device/{quote(other, safe='')}"}
        return _new("Choose its role", "device_roles", device=name)

    def unmanaged_switch(self, name: str) -> Link | None:
        feed = self._feeds.get(name)
        if feed in self._unmanaged:
            return _entry("Change on Settings", "unmanaged_switches", self._unmanaged[feed])
        if feed is None or not _has_entry_form(feed):
            return None
        return _new("Name this switch", "unmanaged_switches",
                    port__device=feed[0], port__port=feed[1])

    def _real_speed(self, port: Port, speed: int | None) -> Link | None:
        if port in self._capacities:
            return _entry("Change the line's real speed", "capacities", self._capacities[port])
        if not speed or not _has_entry_form(port):
            return None
        return _new("Set the line's real speed", "capacities",
                    port__device=port[0], port__port=port[1])

    def _port(self, port: Port, speed: int | None, found: set[str], cabled: bool) -> list[Link]:
        """A port's shortcuts. `found` is who reports a cable on it, and
        `cabled` whether a cable can end on it at all."""
        cable = next((rid for rid, *ends in self._cables if port in ends), None)
        switch = self._unmanaged.get(port)
        free = (cabled and _has_entry_form(port) and not cable and not switch
                and not found.intersection(self._observed))
        at = {"port__device": port[0], "port__port": port[1]}
        return [link for link in (
            _entry("Change the cable", "cables", cable) if cable else
            _new("Add a cable", "cables", from__device=port[0], from__port=port[1])
            if free else None,
            _entry("Change the unmanaged switch", "unmanaged_switches", switch) if switch else
            _new("Name the unmanaged switch" if "fdb-inference" in found
                 else "Add an unmanaged switch", "unmanaged_switches", **at)
            if free and self._roles.get(port[0]) in TOPO_ROLES else None,
            self._real_speed(port, speed)) if link]

    # --- a page at a time ---

    def device(self, page: Mapping[str, Any]) -> dict[str, Any]:
        """For `device_view.device_page`: the device's own shortcut, each
        port's, the entry behind each of `links`, and the far ends that are
        no device."""
        d = page["d"]
        name = d["name"]
        cables = [((x["a_device"], x["a_interface"]), (x["b_device"], x["b_interface"]))
                  for x in page["links"]]
        found = {p: {x["source"] for x in links} for p, links in page["links_by_port"].items()}
        # a link can also name a port by its description, as LLDP does
        for ends, x in zip(cables, page["links"]):
            for device, port in ends:
                if device == name:
                    found.setdefault(port, set()).add(x["source"])
        ports = {p["name"]: self._port((name, p["name"]), p["speed_bps"],
                                       found.get(p["name"], set())
                                       | found.get(p["description"] or p["name"], set()),
                                       # a VM's NIC ends on a virtual switch
                                       cabled=not d["parent"])
                 for p in page["ports"] if port_kind(p["name"]) in ("physical", "lag")}
        declared = [x["source"] == "declared" for x in page["links"]]
        return {
            "own": (self.unmanaged_switch(name) if d["role"] == "unmanaged-switch"
                    else _new("Add another name", "aliases", device=name)),
            "role": self.role(name),
            "ports": {p: links for p, links in ports.items() if links},
            "links": [self.cable(*ends) if mine else None
                      for ends, mine in zip(cables, declared)],
            # the far end of your own cable is a name you chose
            "unknown": {end[0]: self.same_device(end[0])
                        for ends, mine in zip(cables, declared) if not mine
                        for end in ends if end[0] not in self._roles}}

    def topology(self, graph: Mapping[str, Any]) -> dict[str, Any]:
        """For `build_topology_graph`: each node's shortcut, and each link's, by
        the view that shows what the setting changes. `from` is the entry that
        a link comes from."""
        speeds = {(r[0], r[1]): r[2] for r in self._conn.execute(
            "SELECT d.name, i.name, i.speed_bps FROM interfaces i "
            "JOIN devices d ON d.id = i.device_id")}
        # the ports whose VLANs a device's config already says
        read = {(r[0], r[1]) for r in self._conn.execute(
            "SELECT DISTINCT device, interface FROM port_vlans")}
        nodes, links = {}, []
        for n in graph["nodes"]:
            nodes[n["name"]] = (
                self.same_device(n["name"]) if n["role"] == "host" else
                self.unmanaged_switch(n["name"]) if n["role"] == "unmanaged-switch" else
                _entry("Change on Settings", "internet", self._providers[n["name"]])
                if n["role"] == "cloud" and n["name"] in self._providers else
                _new("Add your provider", "internet") if n["role"] == "cloud" else None)
        for e in graph["links"]:
            a, b = (e["source"], e["a_interface"]), (e["target"], e["b_interface"])
            if e["evidence"] in NOT_CABLE:
                rid = self._components.get((a[0], b[0])) if e["evidence"] == "oob" else None
                links.append({"from": _entry("", "components", rid)} if rid else None)
                continue
            # the end to name: a port that patchbay knows, a switch's first
            ends = sorted((p for p in (a, b) if p in speeds and _has_entry_form(p)),
                          key=lambda p: self._roles.get(p[0]) != "switch")
            filtered = next((self._filters[p] for p in (a, b) if p in self._filters), None)
            guessed = len(e["vlans"] or ()) > 1 and "host" not in e["cls"].split() \
                and not read.intersection((a, b))
            # an internet line is the usual one; a port's own page has the rest
            slower = next((p for p in (a, b) if p in self._capacities),
                          next(iter(ends), None) if e["evidence"] == "wan" else None)
            links.append({
                "from": self.cable(a, b) if e["evidence"] == "declared" else
                _entry("", "internet", self._landings[a])
                if e["evidence"] == "wan" and a in self._landings else None,
                "vlan": _entry("Change its VLANs", "vlan_filters", filtered) if filtered else
                _new("Limit its VLANs", "vlan_filters", port__device=ends[0][0],
                     port__port=ends[0][1]) if guessed and ends else None,
                "load": self._real_speed(slower, speeds.get(slower)) if slower else None})
        return {"nodes": {n: link for n, link in nodes.items() if link}, "links": links}

    def routed(self, graph: Mapping[str, Any]) -> dict[str, Any]:
        """For `build_routed_graph`: each network's place in the order, and the
        wired hosts that can be another name for a device. A wireless client
        isn't one: its access point says who it is."""
        rails = {r["key"]: r for r in graph["rails"]}
        names = rail_names(rails)
        networks = {}
        for key, r in rails.items():
            rid = next((rid for text, rid in self._order.items() if names.get(text) == key), None)
            text = str(r["vid"]) if r["vid"] is not None else r["name"]
            if rid:
                networks[key] = _entry("Change its place in the order", "routed_order", rid)
            elif len(rails) > 1 and names.get(text.strip().lower()) == key:
                networks[key] = _new("Set its place in the order", "routed_order", network=text)
        hosts = {}
        for label in {h["name"] for h in graph["hosts"]}.union(
                *(r["host_names"] for r in graph["rails"])):
            name = canonical_name(label)
            if not name or label in self._roles or _is_address(name):
                continue
            if link := self.same_device(name):
                hosts[label] = link
        return {"networks": networks, "hosts": hosts}

    def alerts(self, items: list[dict]) -> dict[str, Link]:
        """By alert key: the entry of a cable you added that is down. Deleting
        it is how you retire one."""
        out = {it["key"]: self.cable(*it["ports"]) for it in items
               if it["rule"] == "link-down" and not it["retirable"]}
        return {key: link for key, link in out.items() if link}


def _is_address(name: str) -> bool:
    try:
        ipaddress.ip_address(name.split("%")[0])
        return True
    except ValueError:
        return False
