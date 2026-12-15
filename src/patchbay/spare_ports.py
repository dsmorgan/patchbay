"""Spare ports (#295): where a cable could go when its port fails.

A switch module dies and the hypervisor uplinks on it go dark. The cable
needs a free port elsewhere that carries the same VLANs, at the speed the
link ran at. `Spares.find` answers that for one port: the free ports on
any switch, the same one included, whose VLANs cover the port's, best
first. The Device page, the snapshot, and the MCP `spare_ports` tool all
read it here, so the three can't disagree.

A spare is a physical port on a switch that is up and not stale, which
still lists the port; oper down and admin up; in no use
(`device_view.busy_ports`, the snapshot's own definition); not a mirror
port, a LAG member, a stack port, or one that can learn VLANs its config
doesn't show (port_roles); and whose VLANs a switch reported (unknown
ones match nothing). The operator's VLAN filters (PATCHBAY_VLAN_FILTER)
narrow what a port carries, as they do for the map. It covers the
target's VLANs when
  an access target:  it is an access port in the same VLAN (exact), or a
                     trunk with that VLAN untagged (ranked lower: it tags
                     more onto the cable);
  a trunk target:    it is a trunk with the same untagged VLAN and every
                     tagged one (exact), or more (a superset, which says
                     what it adds).
A VLAN in a port's config doesn't reach the port unless it reaches the
switch: a spare on another switch needs a path to it from the target's
switch for every target VLAN, over switch-to-switch cables that are up
(both ports, and both switches fresh), whose ends both carry the VLAN (an
end whose VLANs aren't known passes it; VLAN filters narrow it). A switch
that no path reaches is left out and counted (`excluded`), and so is one
whose cables to other switches are all down, or whose port list is stale.
From a target switch that is dead or cut off, each VLAN walks from the
switches its cables carried the VLAN to, and a spare on one of those
takes the VLAN there, even if it goes no further. With no cable known from the
target's switch, each VLAN must at least leave the spare's switch on an
uplink that's up, and the spare is kept with its reach unknown, and
marked; so is a spare on a switch with no cable to another switch known. Nor is a spare on the device at
the other end of the target's own cable, by stated evidence (LLDP, UniFi,
declared, or a remembered cable): that would loop the cable back into it.

Ranking, in tiers: ordinary spares; then ports that may not be free (a
description, or up within RECENT_S); then, when the target is down, its
own switch's ports on the same module, if none of its ports is up: they
likely died with it. Within a tier, a spare at least as fast as the
target first, then one of unknown speed, then a slower one (listed, and
marked); then exact before superset before a trunk for an access port,
fewer extra VLANs first, and VLANs from a recent backup before an old
one. A rating comes from a port's name or its last speed, never its
media: patchbay can't see which module or cable a port holds.

A hypervisor NIC or any other port that isn't a switch's stands for the
switch port at the far end of its cable: that port's VLANs are what the
spare must carry. Read-only: this suggests, and changes nothing.
"""

from __future__ import annotations

import sqlite3

from . import db, device_view
from .attention import DEVICE_STALE_S, PORT_DOWN_STATES, human_age, human_speed
from .ports import best_speed, is_management, natural, port_kind

# the roles whose ports a cable moves to, whose VLANs say what a port
# carries, and whose cables to each other carry VLANs: a router or a
# firewall routes them, so a VLAN reaches no further over one
SWITCH_ROLES = frozenset({"switch"})
# port_roles that keep a port from being a spare: a mirror port, a LAG
# member (its VLANs are the LAG's), a stack port, one that can learn VLANs
NOT_SPARE = ("monitor-dst", "monitor-src", "lag-member", "stacking", "vlans-hidden")
# a port that ran this recently had something plugged in
RECENT_S = 7 * 86400
# spares per port: a snapshot lists a few, the Device page more
SNAPSHOT_LIMIT = 5
PAGE_LIMIT = 20
# link evidence by trust, for a NIC with more than one cable on record: a
# stated link, then a stated cable the link-down rule remembers, then
# what hints and MAC tables suggest
KNOWN_CABLE = "known-cable"
_SOURCE_ORDER = ("lldp", "unifi", "declared", KNOWN_CABLE, "vsphere-hint",
                 "fdb-uplink", "fdb-inference", "fdb", "inference")
# what says a cable is there, rather than suggests it
STATED = frozenset({"lldp", "unifi", "declared", KNOWN_CABLE})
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


def _vids(ids) -> str:
    return ", ".join(map(str, sorted(ids)))


def _vlans(ids, one: str, many: str) -> str:
    """'VLAN 40 <one>' or 'VLANs 20, 40 <many>'."""
    return (f"VLAN {_vids(ids)} {one}" if len(ids) == 1
            else f"VLANs {_vids(ids)} {many}")


def _module(name: str) -> str | None:
    """A port's module: its name up to the last slash (1/2 of 1/2/1)."""
    name = name.removeprefix("ethernet")
    return name.rsplit("/", 1)[0] if "/" in name else None


def _col(row, key: str):
    return row[key] if row is not None and key in row.keys() else None


class Spares:
    """One read of the database, answering for any number of ports: the
    Device page and the snapshot ask for many at once. `settings` brings
    the operator's VLAN filters."""

    def __init__(self, conn: sqlite3.Connection, settings=None):
        from .normalize import resolve_declarations

        self.conn = conn
        self.now = db.now()
        self.devices = {r["name"]: r for r in conn.execute("SELECT * FROM devices")}
        self.ports: dict[str, list] = {}
        for r in conn.execute(
                "SELECT d.name AS dev, i.* FROM interfaces i "
                "JOIN devices d ON d.id = i.device_id ORDER BY i.ifindex, i.name"):
            self.ports.setdefault(r["dev"], []).append(r)
        self.roles: dict[str, dict[str, dict[str, str]]] = {}
        for r in conn.execute("SELECT device, interface, role, detail FROM port_roles"):
            self.roles.setdefault(r["device"], {}).setdefault(
                r["interface"], {})[r["role"]] = r["detail"] or ""
        filters = getattr(settings, "vlan_filters", None) or {}
        self.filters = resolve_declarations(conn, None, None, filters)[2] if filters else {}
        self.busy = device_view.busy_ports(conn)
        # each port's far ends, most trusted first
        rank = {s: i for i, s in enumerate(_SOURCE_ORDER)}
        rows = [(rank.get(r["source"], len(rank)), r) for r in conn.execute(
            "SELECT a_device, a_interface, b_device, b_interface, source FROM links")]
        rows += [(rank[KNOWN_CABLE], r) for r in conn.execute(
            "SELECT a_device, a_interface, b_device, b_interface FROM known_cables "
            "WHERE retired_at IS NULL")]
        self.cables: dict[tuple[str, str], list[tuple[str, str]]] = {}
        self.stated: dict[tuple[str, str], list[tuple[str, str]]] = {}
        stated = {rank[s] for s in STATED}
        for i, r in sorted(rows, key=lambda x: x[0]):
            a, b = (r["a_device"], r["a_interface"]), (r["b_device"], r["b_interface"])
            for near, far in ((a, b), (b, a)):
                if near[1] and near[1] != "?":
                    self.cables.setdefault(near, []).append(far)
                    if i in stated:
                        self.stated.setdefault(near, []).append(far)
        self.link_down = set(device_view.alert_ports(conn, "link-down"))
        # ports their device lost (#491), which link-down counts as down
        from .normalize import lost_ports
        self.lost = lost_ports(conn, settings, now=self.now)
        self._views: dict[str, tuple[dict, dict]] = {}
        self._uplinks: dict[str, list[tuple[str, str, str, bool]]] | None = None
        self._walks: dict[tuple[str, int], set[str]] = {}
        self._pool: list[dict] | None = None
        self._stale: list[dict] = []

    # --- lookups ---------------------------------------------------------

    def views(self, dev: str) -> tuple[dict, dict]:
        if dev not in self._views:
            self._views[dev] = device_view.port_vlan_views(
                self.conn, dev, self.ports.get(dev, []))
        return self._views[dev]

    def view(self, dev: str, name: str) -> dict | None:
        """A port's VLAN view with the operator's filter applied: a filter
        names the only VLANs that pass the port."""
        vp = device_view.for_port(self.views(dev)[0], name)
        f = self.filters.get((dev, name)) or self.filters.get(
            (dev, name.removeprefix("ethernet")))
        if vp is None or f is None or vp["mode"] == "routed":
            return vp
        u = [v for v in vp["untagged"] if v in f]
        t = [v for v in vp["tagged"] if v in f]
        us, ts = ",".join(map(str, u)), ",".join(map(str, t))
        return {**vp, "untagged": u, "tagged": t, "mode": "trunk" if t else "access",
                "text": (f"{us}u {ts}" if us else ts) if t else us,
                "why": vp["why"] + "; narrowed by a VLAN filter you set"}

    def port_roles(self, dev: str, name: str) -> dict[str, str]:
        roles = self.roles.get(dev, {})
        return roles.get(name.removeprefix("ethernet")) or roles.get(name) or {}

    def port(self, dev: str, name: str):
        """The interface row `name` names on `dev`, by either name the
        device template knows a port by, or None."""
        for p in self.ports.get(dev, []):
            if name in (p["name"], p["name"].removeprefix("ethernet")):
                return p
        return None

    def far_ends(self, dev: str, name: str, stated: bool = False) -> list[tuple[str, str]]:
        """The far ends of a port's cables, most trusted first; with
        `stated`, only those that stated evidence names."""
        cables = self.stated if stated else self.cables
        ends = cables.get((dev, name), []) + (
            cables.get((dev, name.removeprefix("ethernet")), [])
            if name.startswith("ethernet") else [])
        return list(dict.fromkeys(ends))

    def alerting(self, dev: str, name: str) -> bool:
        return any((dev, n) in self.link_down
                   for n in (name, name.removeprefix("ethernet")))

    def cabled(self, dev: str, name: str) -> bool:
        """A cable is on record at the port, or link-down is about it."""
        return bool(self.far_ends(dev, name)) or self.alerting(dev, name)

    def _role(self, dev: str) -> str:
        row = self.devices.get(dev)
        return (row["role"] or "") if row is not None else ""

    def switch_end(self, dev: str, name: str) -> tuple[str, str] | None:
        """The switch port at the far end of a port's cable, if any."""
        return next(((d, i) for d, i in self.far_ends(dev, name)
                     if i and i != "?" and self._role(d) in SWITCH_ROLES), None)

    def _carried(self, dev: str, name: str) -> set[int] | None:
        """The VLANs a fabric cable's end passes; None when unknown (all)."""
        vp = self.view(dev, name)
        if vp is None or vp.get("source") == "subnet":
            return None
        return set(vp["untagged"]) | set(vp["tagged"])

    def _port_down(self, dev: str, name: str) -> bool:
        """The port reports down, its device lost it (normalize.lost_ports,
        as link-down counts it, #491), or its switch is down or stale. A
        port with no row, or no status, isn't known to be down."""
        drow = self.devices.get(dev)
        if drow is None or device_view.device_gone(drow) or (dev, name) in self.lost:
            return True
        p = self.port(dev, name)
        return p is not None and (p["oper_status"] or "").lower() in PORT_DOWN_STATES

    def uplinks(self, dev: str) -> list[tuple[str, str, str, bool]]:
        """A switch's cables to other switches: (port, far switch, far
        port, up), with up meaning neither end is known to be down."""
        if self._uplinks is None:
            self._uplinks = {}
            for (d, near), fars in self.cables.items():
                if self._role(d) not in SWITCH_ROLES:
                    continue
                for fd, fi in fars:
                    if fd == d or not fi or fi == "?" or self._role(fd) not in SWITCH_ROLES:
                        continue
                    up = not (self._port_down(d, near) or self._port_down(fd, fi))
                    self._uplinks.setdefault(d, []).append((near, fd, fi, up))
        return self._uplinks.get(dev, [])

    def _passes(self, dev: str, near: str, fd: str, fi: str, vid: int) -> bool:
        """Both ends of a cable carry VLAN `vid`, or aren't known not to."""
        a, b = self._carried(dev, near), self._carried(fd, fi)
        return (a is None or vid in a) and (b is None or vid in b)

    def walk(self, starts: tuple[str, ...], vid: int) -> set[str]:
        """The switches that VLAN `vid` reaches from `starts` over uplinks
        that are up, whose ends both pass it."""
        key = (starts, vid)
        if key not in self._walks:
            seen, todo = set(starts), list(starts)
            while todo:
                d = todo.pop()
                for near, fd, fi, up in self.uplinks(d):
                    if up and fd not in seen and self._passes(d, near, fd, fi, vid):
                        seen.add(fd)
                        todo.append(fd)
            self._walks[key] = seen
        return self._walks[key]

    def _leaves(self, dev: str, vid: int) -> bool:
        """VLAN `vid` leaves switch `dev` on an uplink that is up."""
        return any(up and self._passes(dev, near, fd, fi, vid)
                   for near, fd, fi, up in self.uplinks(dev))

    def reach(self, start: str, dev: str, need: set[int]) -> tuple[str, set[int], str | None]:
        """Whether the VLANs `need` reach switch `dev` from the target's
        switch `start`: (how, the VLANs that don't, why). `how` is "same",
        "known" (`why` can add context), "unknown" (kept, `why` says what's
        missing), or "out" (left out, `why` says why).

        From a switch with an uplink that's up, each VLAN walks the uplinks
        that are up. From one whose uplinks are all down (dead, or cut off:
        the outage this is for), it starts at the neighbors that its cables
        carried the VLAN to, by their config: a spare on one of them takes
        the VLAN where it went, even if the cable it came by is down and
        the VLAN goes no further. A switch with no cable to another known
        still needs each VLAN to leave the spare's switch on an uplink
        that's up: one that doesn't is confined to that switch."""
        if dev == start:
            return "same", set(), None
        links = self.uplinks(dev)
        if not links:
            return "unknown", set(), f"no cable from {dev} to another switch is known"
        dev_up = any(up for *_, up in links)
        own = self.uplinks(start)
        if own and not any(up for *_, up in own):
            miss = set()
            for v in need:
                seeds = tuple(sorted({fd for near, fd, fi, _ in own
                                      if not device_view.device_gone(self.devices[fd])
                                      and self._passes(start, near, fd, fi, v)}))
                if dev not in seeds and not (dev_up and dev in self.walk(seeds, v)):
                    miss.add(v)
            if not miss:
                return "known", set(), f"{start}'s uplinks are down"
            if not dev_up:
                return "out", miss, f"{dev}'s uplinks are down"
            return "out", miss, (
                f"{start}'s uplinks are down, and {_vlans(miss, 'doesn', 'don')}'t reach "
                f"{dev} from the neighbors of {start} that carried "
                f"{'it' if len(miss) == 1 else 'them'}")
        if not dev_up:
            return "out", set(need), f"{dev}'s uplinks are down"
        if own:
            miss = {v for v in need if dev not in self.walk((start,), v)}
            return (("out", miss, f"{_vlans(miss, 'doesn', 'don')}'t reach {dev} from "
                     f"{start} over uplinks that are up") if miss else ("known", set(), None))
        island = {v for v in need if not self._leaves(dev, v)}
        return (("out", island, f"{_vlans(island, 'goes', 'go')} no further than {dev} "
                 "on uplinks that are up") if island else
                ("unknown", set(), f"no cable from {start} to another switch is known"))

    # --- the spares ------------------------------------------------------

    def pool(self) -> list[dict]:
        """Every port that can take a cable now, with its VLAN view. The
        ports that could but for a stale port list go to `_stale`."""
        if self._pool is not None:
            return self._pool
        self._pool = []
        fresh = self.now - DEVICE_STALE_S
        for dev, drow in sorted(self.devices.items()):
            if self._role(dev) not in SWITCH_ROLES or device_view.device_gone(drow):
                continue
            busy = self.busy.get(dev, set())
            physical = [p for p in self.ports.get(dev, []) if port_kind(p["name"]) == "physical"]
            # a fresh switch whose ports are all stale: its port list stopped
            # coming, and its spares are counted, not dropped unsaid
            listless = bool(physical) and all(
                (_col(p, "last_seen") or 0) < fresh for p in physical)
            for p in physical:
                # a stale port on a switch that lists others: its last
                # report no longer lists it
                if ((not listless and (_col(p, "last_seen") or 0) < fresh)
                        or (p["oper_status"] or "").lower() not in PORT_DOWN_STATES
                        # an admin-down port needs a config change first
                        or (p["admin_status"] or "").lower() != "up"
                        or device_view.in_use(busy, p["name"])
                        # an out-of-band management port isn't a data port
                        or is_management(p["name"])
                        or set(self.port_roles(dev, p["name"])) & set(NOT_SPARE)):
                    continue
                vp = self.view(dev, p["name"])
                # unknown, routed, a trunk that allows nothing, or a guess
                # from an address: none says what the port carries
                if (vp is None or vp["mode"] == "routed"
                        or not (vp["untagged"] or vp["tagged"])
                        or vp.get("source") == "subnet"):
                    continue
                (self._stale if listless else self._pool).append(
                    {"device": dev, "port": p["name"], "p": p, "vp": vp,
                     "speed_bps": best_speed(p)})
        return self._pool

    def find(self, device: str, port: str) -> dict:
        """The spares for `port` on `device` (a name or an alias), best
        first. Keys: `device` and `port` as resolved, `alias_of`,
        `device_found`, `port_found`; `target` (device, port) whose VLANs
        a spare must carry, `via` the asked (device, port) when the target
        is the far end of its cable; the target's `vlans` view, its
        `speed_bps` with `speed_from`, and `notes` about it; `reason` when
        no list can be made; `candidates`, each {device, port, p, vp,
        match, adds, speed_bps, speed_fit, tier, may_be_in_use,
        same_device, reach_known, vlans_old, notes}; and `excluded`, the
        spares left out because a target VLAN doesn't reach their switch,
        its uplinks are down, or its port list is stale: [{device, count,
        missing, reason}]."""
        out: dict = {"device": device, "port": port, "alias_of": None,
                     "device_found": False, "port_found": False, "target": None,
                     "via": None, "vlans": None, "speed_bps": None, "speed_from": None,
                     "notes": [], "reason": None, "candidates": [], "excluded": []}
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
        vp = self.view(tdev, tname)
        roles = self.port_roles(tdev, tname)
        speed, speed_from = target_speed(trow)
        if speed is None and out["via"]:
            speed, speed_from = target_speed(row)   # the NIC's own, then
        out.update(vlans=vp, speed_bps=speed, speed_from=speed_from)
        here = f"{tdev} {tname}"
        if "monitor-dst" in roles:
            out["reason"] = (f"{here} is a mirror destination: it sends copies "
                             "of other ports' traffic and carries no VLANs of its own")
        elif "stacking" in roles:
            out["reason"] = f"{here} is a stack port: it carries the stack, not VLANs"
        elif "vlans-hidden" in roles:
            out["reason"] = (f"{here} can carry VLANs that its config doesn't show "
                             f"({roles['vlans-hidden']}), so what a spare must carry "
                             "isn't known")
        elif vp is None or vp.get("source") == "subnet":
            out["reason"] = (f"the VLANs on {here} aren't known: no config "
                             "backup or port group names them")
        elif vp["mode"] == "routed":
            out["reason"] = f"{here} is routed: it carries no VLANs"
        elif not (vp["untagged"] or vp["tagged"]):
            out["reason"] = f"{here} allows no VLANs"
        if out["reason"]:
            return out
        notes = out["notes"]
        if "monitor-src" in roles:
            notes.append({"text": f"{tname} is mirrored ({roles['monitor-src']}); "
                                  "a spare won't be", "warn": True})
        if "lag-member" in roles:
            notes.append({"text": f"{tname} is a {roles['lag-member']}; a spare "
                                  "carries its VLANs but isn't in the LAG", "warn": True})
        notes += self._backup_notes(vp, "its VLANs")
        # a dead target's module siblings likely died with it, unless a
        # port on the module is up: then the module works (one dead port
        # on a fixed-port switch says nothing of the other 47)
        dead = (trow is not None and (trow["oper_status"] or "").lower() in PORT_DOWN_STATES
                or self.alerting(tdev, tname))
        module = _module(tname) if dead else None
        if module is not None and any(
                _module(p["name"]) == module and (p["oper_status"] or "").lower() == "up"
                for p in self.ports.get(tdev, [])):
            module = None
        need = set(vp["untagged"]) | set(vp["tagged"])
        # the cable's other end is on these: a spare there would loop it
        # back into the device it comes from. Only a stated cable says so:
        # a MAC table's guess can name a switch further along
        far = {d for d, _ in self.far_ends(tdev, tname, stated=True)} - {tdev}
        # the target's switch is cut off: its own spares say so
        isolated = bool(self.uplinks(tdev)) and not any(up for *_, up in self.uplinks(tdev))
        cands, excluded = [], {}

        def leave_out(dev: str, reason: str, missing=()):
            e = excluded.setdefault(dev, {"device": dev, "count": 0, "missing": set(),
                                          "reason": reason})
            e["count"] += 1
            e["missing"] |= set(missing)

        for c in self.pool():
            if (c["device"], c["port"]) == (tdev, tname) or c["device"] in far:
                continue
            m = covers(vp, c["vp"])
            if m is None:
                continue
            how, miss, why = self.reach(tdev, c["device"], need)
            if how == "out":
                leave_out(c["device"], why, miss)
                continue
            sibling = (module is not None and c["device"] == tdev
                       and _module(c["port"]) == module)
            cands.append(self._candidate(
                c, m, tdev, tname, speed, sibling,
                reach_note=why if how in ("unknown", "known") else
                f"{tdev}'s uplinks are down" if how == "same" and isolated
                else None, reach_known=how != "unknown"))
        for c in self._stale:
            if ((c["device"], c["port"]) != (tdev, tname) and c["device"] not in far
                    and covers(vp, c["vp"]) is not None):
                leave_out(c["device"], f"{c['device']}'s port list is stale")
        cands.sort(key=lambda c: (
            c["tier"], SPEED_RANK[c["speed_fit"]], MATCH_RANK[c["match"]],
            len(c["adds"]), c["vlans_old"], not c["reach_known"],
            # a slower spare: the fastest of them first
            -(c["speed_bps"] or 0) if c["speed_fit"] == "slower" else 0,
            c["device"], natural(c["port"])))
        out["candidates"] = cands
        for e in sorted(excluded.values(), key=lambda e: e["device"]):
            out["excluded"].append({**e, "missing": sorted(e["missing"])})
        return out

    @staticmethod
    def _backup_notes(vp: dict, what: str) -> list[dict]:
        b = vp.get("backup")
        if b and b["unknown"]:
            return [{"text": f"{what} come from a backup of unknown time", "warn": True}]
        if b and b["old"]:
            return [{"text": f"{what} come from a backup {human_age(b['age_min'])} old",
                     "warn": True}]
        return []

    def _candidate(self, c: dict, m: tuple[str, list[int]], tdev: str, tname: str,
                   speed: int | None, sibling: bool, reach_note: str | None,
                   reach_known: bool) -> dict:
        match, adds = m
        vp, cs, p = c["vp"], c["speed_bps"], c["p"]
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
        last = _col(p, "last_speed_bps")
        if fit == "fast_enough" and last and last < speed:
            # rated for it, but what's in it ran slower: a module or cable
            notes.append({"text": f"{human_speed(cs)} port, last ran at {human_speed(last)}",
                          "warn": True})
        elif fit == "fast_enough":
            notes.append({"text": f"fast enough for {human_speed(speed)}", "warn": False})
        elif fit == "slower":
            notes.append({"text": f"{human_speed(cs)}, slower than {human_speed(speed)}",
                          "warn": True})
        else:
            notes.append({"text": "speed unknown" if cs is None
                          else f"{human_speed(cs)}; the cable's speed is unknown",
                          "warn": False})
        notes += self._backup_notes(vp, "VLANs")
        if reach_note:
            notes.append({"text": reach_note if reach_known
                          else f"VLAN reach unknown: {reach_note}", "warn": True})
        # may not be free: someone labeled it, or something ran in it lately
        doubt = False
        if p["description"]:
            notes.append({"text": f"described as '{p['description']}': check it's free",
                          "warn": True})
            doubt = True
        at = _col(p, "last_speed_at")
        if at and self.now - at < RECENT_S:
            notes.append({"text": f"was up {human_age((self.now - at) / 60)} ago",
                          "warn": True})
            doubt = True
        if sibling:
            notes.append({"text": f"on the same module as {tname}, which is down, "
                                  "and no port on it is up", "warn": True})
        b = vp.get("backup")
        return {**c, "match": match, "adds": adds, "speed_fit": fit,
                "tier": 2 if sibling else 1 if doubt else 0, "may_be_in_use": doubt,
                "same_device": c["device"] == tdev, "reach_known": reach_known,
                "vlans_old": bool(b and b["old"]), "notes": notes}


def spare_ports(conn: sqlite3.Connection, device: str, port: str, settings=None) -> dict:
    """`Spares.find` for one port."""
    return Spares(conn, settings).find(device, port)


def capped(result: dict, limit: int) -> dict:
    """A result with at most `limit` candidates, and `more`: how many it left out."""
    cands = result["candidates"]
    return {**result, "candidates": cands[:limit], "more": max(0, len(cands) - limit)}


def for_device(conn: sqlite3.Connection, page: dict, settings=None) -> dict[str, dict]:
    """The Device page's spares: each listed port with a cable on record
    or a link-down alert about it -> its capped result."""
    spares = Spares(conn, settings)
    dev = page["d"]["name"]
    return {p["name"]: capped(spares.find(dev, p["name"]), PAGE_LIMIT)
            for p in page["ports"] if spares.cabled(dev, p["name"])}


def for_snapshot(conn: sqlite3.Connection, settings=None) -> dict[str, list[dict]]:
    """The snapshot's spares, worked out ahead so they read offline: for
    each switch port with a cable on record, and each port anywhere that
    link-down is about, by device, in port order, capped."""
    spares = Spares(conn, settings)
    out: dict[str, list[dict]] = {}
    for dev in sorted(spares.devices):
        switch = spares._role(dev) in SWITCH_ROLES
        for p in sorted(spares.ports.get(dev, []), key=lambda p: natural(p["name"])):
            if port_kind(p["name"]) != "physical":
                continue
            if spares.alerting(dev, p["name"]) or (switch and spares.far_ends(dev, p["name"])):
                out.setdefault(dev, []).append(
                    capped(spares.find(dev, p["name"]), SNAPSHOT_LIMIT))
    return out
