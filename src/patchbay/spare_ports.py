"""Spare ports (#295): where a cable could go when its port fails.

A switch module dies and the hypervisor uplinks on it go dark. The cable
needs a free port elsewhere that carries the same VLANs, at the speed the
link ran at. `Spares.find` answers that for one port: the free ports on
any switch, the same one included, whose VLANs cover the port's, best
first. The Device page, the snapshot, and the MCP `spare_ports` tool all
read it here, so the three can't disagree.

A spare is a physical port on a switch that is up and not stale, oper
down and admin up, in no use (`device_view.busy_ports`, the snapshot's
own definition), not a mirror source or destination, and whose VLANs a
switch reported (unknown ones match nothing). It covers the target's
VLANs when
  an access target:  it is an access port in the same VLAN (exact), or a
                     trunk with that VLAN untagged (ranked lower: it tags
                     more onto the cable);
  a trunk target:    it is a trunk with the same untagged VLAN and every
                     tagged one (exact), or more (a superset, which says
                     what it adds).
Ranking: a spare at least as fast as the target first, then one of
unknown speed, then a slower one (listed, and marked); within each, exact
before superset before a trunk for an access port, fewer extra VLANs
first, and VLANs from a recent backup before an old one. A rating comes
from a port's name or its last speed, never its media: patchbay can't
see which module or cable a port holds.

A hypervisor NIC or any other port that isn't a switch's stands for the
switch port at the far end of its cable: that port's VLANs are what the
spare must carry. Read-only: this suggests, and changes nothing.
"""

from __future__ import annotations

import sqlite3

from . import device_view
from .attention import PORT_DOWN_STATES, human_age, human_speed
from .ports import best_speed, natural, port_kind

# the roles whose ports a cable moves to, and whose VLANs say what a
# port carries
SWITCH_ROLES = frozenset({"switch"})
# spares per port: a snapshot lists a few, the Device page more
SNAPSHOT_LIMIT = 5
PAGE_LIMIT = 20
# link evidence by trust, for a NIC with more than one cable on record
_SOURCE_ORDER = ("lldp", "unifi", "declared", "vsphere-hint", "fdb-uplink")
MATCH_RANK = {"exact": 0, "superset": 1, "trunk": 2}
SPEED_RANK = {"fast_enough": 0, "unknown": 1, "slower": 2}


def covers(target: dict, cand: dict) -> tuple[str, list[int]] | None:
    """How VLAN view `cand` covers `target`: ("exact", []), ("superset",
    the tagged VLANs it adds), ("trunk", the VLANs a trunk would tag onto
    an access port's cable), or None when it doesn't."""
    tu, tt = set(target["untagged"]), set(target["tagged"])
    cu, ct = set(cand["untagged"]), set(cand["tagged"])
    if target["mode"] == "access":
        if cu != tu:
            return None
        return ("exact", []) if cand["mode"] == "access" else ("trunk", sorted(ct))
    if cand["mode"] != "trunk" or cu != tu or not tt <= ct:
        return None
    return ("exact", []) if ct == tt else ("superset", sorted(ct - tt))


def target_speed(port) -> tuple[int | None, str | None]:
    """The speed a cable ran at on `port`, and where it comes from: the
    current speed while up, else the last speed seen, else what a down
    port still reports, else its rating."""
    def col(key: str):
        return port[key] if port is not None and key in port.keys() else None
    up = (col("oper_status") or "").lower() == "up"
    for value, why in ((col("speed_bps") if up else None, "current"),
                       (col("last_speed_bps"), "last"),
                       (col("speed_bps"), "reported"),
                       (col("rated_speed_bps"), "rated")):
        if value:
            return value, why
    return None, None


def _vids(ids: list[int]) -> str:
    return ", ".join(map(str, ids))


class Spares:
    """One read of the database, answering for any number of ports: the
    Device page and the snapshot ask for many at once."""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.devices = {r["name"]: r for r in conn.execute("SELECT * FROM devices")}
        self.ports: dict[str, list] = {}
        for r in conn.execute(
                "SELECT d.name AS dev, i.* FROM interfaces i "
                "JOIN devices d ON d.id = i.device_id ORDER BY i.ifindex, i.name"):
            self.ports.setdefault(r["dev"], []).append(r)
        self.busy = device_view.busy_ports(conn)
        # each port's far ends, by trust: links rows, then the cables the
        # link-down rule remembers after the links expired
        rank = {s: i for i, s in enumerate(_SOURCE_ORDER)}
        rows = sorted(conn.execute(
            "SELECT a_device, a_interface, b_device, b_interface, source FROM links"),
            key=lambda r: rank.get(r["source"], len(rank)))
        rows += list(conn.execute(
            "SELECT a_device, a_interface, b_device, b_interface FROM known_cables "
            "WHERE retired_at IS NULL"))
        self.cables: dict[tuple[str, str], list[tuple[str, str]]] = {}
        for r in rows:
            a, b = (r["a_device"], r["a_interface"]), (r["b_device"], r["b_interface"])
            for near, far in ((a, b), (b, a)):
                if near[1] and near[1] != "?":
                    self.cables.setdefault(near, []).append(far)
        self.link_down = set(device_view.alert_ports(conn, "link-down"))
        self._views: dict[str, tuple[dict, dict]] = {}
        self._pool: list[dict] | None = None

    # --- lookups ---------------------------------------------------------

    def views(self, dev: str) -> tuple[dict, dict]:
        if dev not in self._views:
            self._views[dev] = device_view.port_vlan_views(
                self.conn, dev, self.ports.get(dev, []))
        return self._views[dev]

    def port(self, dev: str, name: str):
        """The interface row `name` names on `dev`, by either name the
        device template knows a port by, or None."""
        for p in self.ports.get(dev, []):
            if name in (p["name"], p["name"].removeprefix("ethernet")):
                return p
        return None

    def far_ends(self, dev: str, name: str) -> list[tuple[str, str]]:
        ends = self.cables.get((dev, name), []) + (
            self.cables.get((dev, name.removeprefix("ethernet")), [])
            if name.startswith("ethernet") else [])
        return list(dict.fromkeys(ends))

    def cabled(self, dev: str, name: str) -> bool:
        """A cable is on record at the port, or link-down is about it."""
        return bool(self.far_ends(dev, name)) or any(
            (dev, n) in self.link_down for n in (name, name.removeprefix("ethernet")))

    def _role(self, dev: str) -> str:
        row = self.devices.get(dev)
        return (row["role"] or "") if row is not None else ""

    def switch_end(self, dev: str, name: str) -> tuple[str, str] | None:
        """The switch port at the far end of a port's cable, if any."""
        return next(((d, i) for d, i in self.far_ends(dev, name)
                     if i and i != "?" and self._role(d) in SWITCH_ROLES), None)

    # --- the spares ------------------------------------------------------

    def pool(self) -> list[dict]:
        """Every port that can take a cable now, with its VLAN view."""
        if self._pool is not None:
            return self._pool
        self._pool = []
        for dev, drow in sorted(self.devices.items()):
            if self._role(dev) not in SWITCH_ROLES or device_view.device_gone(drow):
                continue
            views, roles = self.views(dev)
            busy = self.busy.get(dev, set())
            for p in self.ports.get(dev, []):
                if (port_kind(p["name"]) != "physical"
                        or (p["oper_status"] or "").lower() not in PORT_DOWN_STATES
                        # an admin-down port needs a config change first
                        or (p["admin_status"] or "").lower() != "up"
                        or device_view.in_use(busy, p["name"])
                        or device_view.for_port(roles, p["name"])):
                    continue
                vp = device_view.for_port(views, p["name"])
                # unknown, routed, a trunk that allows nothing, or a guess
                # from an address: none says what the port carries
                if (vp is None or vp["mode"] == "routed"
                        or not (vp["untagged"] or vp["tagged"])
                        or vp.get("source") == "subnet"):
                    continue
                self._pool.append({"device": dev, "port": p["name"], "p": p, "vp": vp,
                                   "speed_bps": best_speed(p)})
        return self._pool

    def find(self, device: str, port: str) -> dict:
        """The spares for `port` on `device` (a name or an alias), best
        first. Keys: `device` and `port` as resolved, `alias_of`,
        `device_found`, `port_found`; `target` (device, port) whose VLANs
        a spare must carry, `via` the asked (device, port) when the target
        is the far end of its cable; the target's `vlans` view and its
        `speed_bps` with `speed_from`; `reason` when no list can be made;
        and `candidates`, each {device, port, p, vp, match, adds,
        speed_bps, speed_fit, same_device, vlans_old, notes}."""
        out: dict = {"device": device, "port": port, "alias_of": None,
                     "device_found": False, "port_found": False, "target": None,
                     "via": None, "vlans": None, "speed_bps": None, "speed_from": None,
                     "reason": None, "candidates": []}
        if device not in self.devices:
            canonical = device_view.alias_target(self.conn, device)
            if canonical is None or canonical not in self.devices:
                out["reason"] = f"no device named {device}"
                return out
            out["alias_of"] = device = canonical
            out["device"] = device
        out["device_found"] = True
        row = self.port(device, port)
        if row is None:
            out["reason"] = f"{device} has no port named {port}"
            return out
        out["port_found"] = True
        out["port"] = port = row["name"]
        tdev, tname, trow = device, port, row
        if self._role(device) not in SWITCH_ROLES:
            end = self.switch_end(device, port)
            if end is None:
                out["reason"] = (f"no cable from {device} {port} to a switch is known, "
                                 "and the switch port's VLANs are what a spare must carry")
                return out
            out["via"] = (device, port)
            tdev, tname = end
            trow = self.port(tdev, tname)
            tname = trow["name"] if trow is not None else tname
        out["target"] = (tdev, tname)
        views, roles = self.views(tdev)
        vp = device_view.for_port(views, tname)
        role = device_view.for_port(roles, tname)
        speed, speed_from = target_speed(trow)
        if speed is None and out["via"]:
            speed, speed_from = target_speed(row)   # the NIC's own, then
        out.update(vlans=vp, speed_bps=speed, speed_from=speed_from)
        if role and role[0] == "monitor-dst":
            out["reason"] = (f"{tdev} {tname} is a mirror destination: it sends copies "
                             "of other ports' traffic and carries no VLANs of its own")
        elif vp is None or vp.get("source") == "subnet":
            out["reason"] = (f"the VLANs on {tdev} {tname} aren't known: no config "
                             "backup or port group names them")
        elif vp["mode"] == "routed":
            out["reason"] = f"{tdev} {tname} is routed: it carries no VLANs"
        elif not (vp["untagged"] or vp["tagged"]):
            out["reason"] = f"{tdev} {tname} allows no VLANs"
        if out["reason"]:
            return out
        cands = []
        for c in self.pool():
            if (c["device"], c["port"]) == (tdev, tname):
                continue
            m = covers(vp, c["vp"])
            if m is None:
                continue
            cands.append(self._candidate(c, m, tdev, speed))
        cands.sort(key=lambda c: (
            SPEED_RANK[c["speed_fit"]], MATCH_RANK[c["match"]], len(c["adds"]),
            c["vlans_old"],
            # a slower spare: the fastest of them first
            -(c["speed_bps"] or 0) if c["speed_fit"] == "slower" else 0,
            c["device"], natural(c["port"])))
        out["candidates"] = cands
        return out

    def _candidate(self, c: dict, m: tuple[str, list[int]], tdev: str,
                   speed: int | None) -> dict:
        match, adds = m
        vp, cs = c["vp"], c["speed_bps"]
        fit = ("unknown" if cs is None or speed is None
               else "fast_enough" if cs >= speed else "slower")
        notes = []
        if match == "exact":
            notes.append({"text": "same VLANs", "warn": False})
        elif match == "superset":
            notes.append({"text": f"also tags {_vids(adds)}", "warn": False})
        else:
            notes.append({"text": "a trunk, untagged in this VLAN"
                          + (f", also tags {_vids(adds)}" if adds else ""), "warn": False})
        if fit == "fast_enough":
            notes.append({"text": f"fast enough for {human_speed(speed)}", "warn": False})
        elif fit == "slower":
            notes.append({"text": f"{human_speed(cs)}, slower than {human_speed(speed)}",
                          "warn": True})
        else:
            notes.append({"text": "speed unknown" if cs is None
                          else f"{human_speed(cs)}; the cable's speed is unknown",
                          "warn": False})
        b = vp.get("backup")
        if b and b["unknown"]:
            notes.append({"text": "VLANs from a backup of unknown time", "warn": True})
        elif b and b["old"]:
            notes.append({"text": f"VLANs from a backup {human_age(b['age_min'])} old",
                          "warn": True})
        return {**c, "match": match, "adds": adds, "speed_fit": fit,
                "same_device": c["device"] == tdev,
                "vlans_old": bool(b and b["old"]), "notes": notes}


def spare_ports(conn: sqlite3.Connection, device: str, port: str) -> dict:
    """`Spares.find` for one port."""
    return Spares(conn).find(device, port)


def capped(result: dict, limit: int) -> dict:
    """A result with at most `limit` candidates, and `more`: how many it left out."""
    cands = result["candidates"]
    return {**result, "candidates": cands[:limit], "more": max(0, len(cands) - limit)}


def for_device(conn: sqlite3.Connection, page: dict) -> dict[str, dict]:
    """The Device page's spares: each listed port with a cable on record
    or a link-down alert about it -> its capped result."""
    spares = Spares(conn)
    dev = page["d"]["name"]
    return {p["name"]: capped(spares.find(dev, p["name"]), PAGE_LIMIT)
            for p in page["ports"] if spares.cabled(dev, p["name"])}


def for_snapshot(conn: sqlite3.Connection) -> dict[str, list[dict]]:
    """The snapshot's spares, worked out ahead so they read offline: for
    each switch port with a cable on record, and each port anywhere that
    link-down is about, by device, in port order, capped."""
    spares = Spares(conn)
    out: dict[str, list[dict]] = {}
    for dev in sorted(spares.devices):
        switch = spares._role(dev) in SWITCH_ROLES
        for p in sorted(spares.ports.get(dev, []), key=lambda p: natural(p["name"])):
            if port_kind(p["name"]) != "physical":
                continue
            alerting = any((dev, n) in spares.link_down
                           for n in (p["name"], p["name"].removeprefix("ethernet")))
            if alerting or (switch and spares.far_ends(dev, p["name"])):
                out.setdefault(dev, []).append(
                    capped(spares.find(dev, p["name"]), SNAPSHOT_LIMIT))
    return out
