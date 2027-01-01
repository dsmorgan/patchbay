"""Entity normalization: one real device = one record.

Sources identify the same box inconsistently — shortname vs FQDN, hostname vs
chassis serial, per-source duplicates. After every poll this pass:

1. canonicalizes device names (domain stripped, lowercased) and merges
   duplicate records, coalescing fields by source priority;
2. rewrites link endpoints that match a device's serial to its name;
3. fuses half-links (two rows for one device pair, each knowing only its
   own port) into a single row with both ports.

Merges are recorded in `aliases` so old names still resolve in the UI.
"""

from __future__ import annotations

import functools
import ipaddress
import json
import logging
import re
import sqlite3
from collections import Counter
from collections.abc import Callable, Iterable
from datetime import datetime

from . import alerting, authoritative, chosen_roles, db, known_cables, link_sources, passed_on, passthroughs, source_kinds
from .words import counted
from .link_sources import DEVICE, INFERRED, LinkSources, marks

log = logging.getLogger(__name__)


def _is_raw_model_code(value: str | None) -> bool:
    """A raw UniFi model code (e.g. "U7PG2") that MODEL_NAMES translates is
    junk in a merge — a row persisted before the translation existed must
    not outrank the translated name. Only EXACT known codes count: a shape
    test (all-caps alphanumeric) also matches real model strings, so an
    untranslated code stays visible as-is rather than being erased."""
    from .collectors.unifi import MODEL_NAMES
    return (value or "") in MODEL_NAMES

# When duplicates merge, the record from the strongest kind of source wins a
# field conflict (source_kinds.KINDS); weaker ones only fill gaps. 'vm' role
# never overrides a network role (a firewall that happens to be a VM is still
# a firewall).
# ...except the model: these kinds describe the hardware itself, while a
# monitoring source's model is its SNMP `hardware` string, the fallback
MODEL_KINDS = (source_kinds.CONTROLLER, source_kinds.HYPERVISOR)
NETWORK_ROLES = {"switch", "router", "firewall", "ap", "hypervisor"}


_DNS_LABEL = re.compile(r"[a-z0-9_](?:[a-z0-9_-]*[a-z0-9_])?")


def _looks_like_domain(suffix: str) -> bool:
    """True when `suffix` reads as a DNS domain ("lan", "example.com",
    "lab1", "k8s.local"): hostname-shaped labels, the last with at least
    one letter. A version number ("04" in "ubuntu-22.04", "9" in
    "centos-7.9") or a logical-port unit ("0" in "ge-0/0/1.0") has none,
    so the name containing it stays whole."""
    labels = suffix.split(".")
    return (all(_DNS_LABEL.fullmatch(lb) for lb in labels)
            and any(c.isalpha() for c in labels[-1]))


def canonical_name(name: str) -> str:
    """One device, one key: a name lowercased, with its DNS domain dropped
    ("sw1.lan" and "SW1" are both "sw1"). Only a real domain suffix is
    dropped. An IP address stays whole, or every host added by address
    would merge into a device named after its first octet, and so does a
    dotted name that isn't an FQDN ("ubuntu-22.04" and "ubuntu-22.10" are
    two VMs, not "ubuntu-22")."""
    n = (name or "").strip().rstrip(".").lower()
    try:
        ipaddress.ip_address(n.split("%", 1)[0])
        return n
    except ValueError:
        pass
    head, dot, suffix = n.partition(".")
    if dot and head and _looks_like_domain(suffix):
        return head
    return n


def host_device_name(host: str) -> str:
    """The device name for a configured host setting ("fw1.lan",
    "https://192.0.2.1:8443/", "[2001:db8::1]"): the host part alone, by
    the same rule as every other source's names."""
    from urllib.parse import urlsplit
    host = (host or "").strip()
    try:
        hostname = urlsplit(host if "://" in host else f"//{host}").hostname
    except ValueError:
        hostname = None
    return canonical_name(hostname or host)


def first_label_of_host(host: str) -> str:
    """The name the firewall collectors derived from a host setting before
    #98 (cut at the first dot, case kept). Kept only to retire it."""
    return (host or "").split("://")[-1].split(":")[0].split(".")[0]


def _first_label(name: str) -> str:
    """The rule canonical_name used before #98: everything up to the first
    dot. Kept only to recognize the aliases that rule wrote."""
    return (name or "").strip().rstrip(".").split(".")[0].lower()


def _identity_key(row: sqlite3.Row) -> str:
    """The name a device row merges under. A switch normalize synthesized
    itself (an inferred `unmanaged@dev:port`, or a declared label) is
    already its own identity: canonicalizing it would lowercase a declared
    "Rack-Switch" into a name the next pass doesn't expect, and the
    declaration would re-create the original beside it every poll."""
    if row["role"] == "unmanaged-switch" and row["source"] in ("inference", "declared"):
        return row["name"]
    return canonical_name(row["name"])


# Name-keyed tables a retired name's rows are dropped from when it has no
# heir. config_revisions is not among them: a config history is a record,
# not a drawing, and it stays readable under the old name.
_NAME_KEYED = (("endpoints", "device"), ("positions", "name"),
               ("device_vlans", "device"), ("port_vlans", "device"),
               ("fdb", "device"), ("rate_history", "device"),
               ("routes", "device"), ("port_roles", "device"),
               ("tunnels", "device"), ("config_backups", "device"))


def pick_heir(old_ip: str | None,
              candidates: list[tuple[str, str | None]]) -> str | None:
    """The one device a retired name most plausibly was, from (name,
    mgmt_ip) candidates: the only candidate, else the only one carrying
    the old name's address. None when that doesn't single one out."""
    if len(candidates) == 1:
        return candidates[0][0]
    same_ip = [n for n, ip in candidates if old_ip and ip == old_ip]
    return same_ip[0] if len(same_ip) == 1 else None


def retire_name(conn: sqlite3.Connection, old: str, heir: str | None) -> None:
    """A device name the identity rule no longer produces goes away.

    With an heir, an alias old -> heir hands everything keyed by the old
    name (links, pins, VLANs, tunnels, routes, config history, known
    cables) to the heir through _rename_refs, which runs later in the same
    normalize; expected-tunnel declarations, which don't follow aliases,
    are moved here. Without one, the old name's rows are dropped, so
    nothing keeps drawing beside the devices that replaced it."""
    if heir == old:
        return
    if heir:
        _set_alias(conn, old, heir, db.ALIAS_MERGE)
        from . import expected_tunnels
        expected_tunnels.rename(conn, old, heir)
        return
    passthroughs.forget(conn, [old])
    passed_on.forget(conn, old)
    for table, col in _NAME_KEYED:
        conn.execute(f"DELETE FROM {table} WHERE {col} = ?", (old,))
    conn.execute("DELETE FROM links WHERE a_device = ? OR b_device = ?", (old, old))
    conn.execute("DELETE FROM known_cables WHERE a_device = ? OR b_device = ?", (old, old))


def forget_links(conn: sqlite3.Connection, names: Iterable[str]) -> None:
    """The discovered link rows of devices that stopped existing go with
    them (#549): a collector calls this with the names whose rows it just
    deleted. A row to a name that is no device can't be drawn, and kept, it
    could still claim a port against a declared cable for as long as its
    other end stayed quiet. A name that a device still holds keeps its rows,
    and declared rows stay: a declaration's lifecycle is the operator's. A
    live switch that still hears the device reports the row again."""
    for name in set(names):
        if conn.execute("SELECT 1 FROM devices WHERE name = ?", (name,)).fetchone():
            continue
        conn.execute("DELETE FROM links WHERE source != 'declared' "
                     "AND (a_device = ? OR b_device = ?)", (name, name))
        passthroughs.forget(conn, [name])
        passed_on.forget(conn, name)


def retire_source_names(conn: sqlite3.Connection, source: str,
                        renames: dict[str, set[str]]) -> None:
    """A collector's own names that #98 changed ({old: {new, ...}}): an
    OPNSENSE_HOST of 192.0.2.1 named the firewall "192", now "192.0.2.1".
    The collector's old device row goes, and the old name is retired with
    the one new name as heir. Two hosts that both cut to the old name had
    their rows mixed under it, so they get none and those rows are dropped.
    Only an all-digit old name qualifies: a first octet is the one name
    #98 changed for these collectors (a dotted name with a letter in its
    last label still strips to the same name). A name another source's
    device holds, by its canonical name (a row not yet normalized, such as
    a just-added "SW-3", counts), or one an alias already hands elsewhere,
    is left alone."""
    held = None
    for old, news in renames.items():
        news = news - {old}
        if not old or not old.isdigit() or not news:
            continue
        conn.execute("DELETE FROM devices WHERE name = ? AND source = ?", (old, source))
        if held is None:
            held = {canonical_name(r[0]) for r in conn.execute("SELECT name FROM devices")}
        if canonical_name(old) in held:
            continue
        heir = next(iter(news)) if len(news) == 1 else None
        prev = conn.execute("SELECT canonical FROM aliases WHERE alias = ?",
                            (old,)).fetchone()
        if prev and prev[0] != heir:
            continue
        retire_name(conn, old, heir)


def _retire_stale_aliases(conn: sqlite3.Connection, keys: dict[str, str],
                          seeds: set[str]) -> None:
    """Drop the aliases the identity rule no longer makes.

    Before #98, every name was cut at its first dot, and each merge wrote
    an alias from the full name to the cut one ("192.0.2.21" -> "192",
    "ubuntu-22.04" -> "ubuntu-22", "Rack-Switch" -> "rack-switch"). Those
    aliases outlive the rule: left in place, _rename_refs would keep
    rewriting the device's links, fdb, routes and pin onto the old merged
    name. An alias is retired when the old rule explains it and the current
    one doesn't, or when its name is a live device that is its own
    identity (an alias must never capture a device). Operator-declared
    (seed) aliases are never touched.

    A merged name left with no alias and no device is retired itself
    (retire_name), its heir picked by pick_heir from the names that were
    merged into it. A merged name a device still holds waits for
    _retire_merge_survivors, which can tell a leftover from a real device."""
    retired: dict[str, list[str]] = {}
    for r in conn.execute("SELECT alias, canonical FROM aliases").fetchall():
        alias, canon = r["alias"], r["canonical"]
        if alias == canon:  # heal identity rows stored by earlier versions
            conn.execute("DELETE FROM aliases WHERE alias = ?", (alias,))
            continue
        if alias in seeds:
            continue
        stale_rule = (_first_label(alias) == canon
                      and keys.get(alias, canonical_name(alias)) != canon)
        captures = keys.get(alias) == alias
        if not (stale_rule or captures):
            continue
        conn.execute("DELETE FROM aliases WHERE alias = ?", (alias,))
        if stale_rule:
            retired.setdefault(canon, []).append(alias)
    ips = dict(conn.execute("SELECT name, mgmt_ip FROM devices").fetchall())
    for canon, olds in retired.items():
        if canon in ips or conn.execute(
                "SELECT 1 FROM aliases WHERE canonical = ?", (canon,)).fetchone():
            continue
        retire_name(conn, canon,
                    pick_heir(None, [(a, ips.get(a)) for a in sorted(olds)]))


# How long a merge survivor may go unreported by its own source while that
# source keeps reporting the names it was merged from (three 5-minute polls)
SURVIVOR_GRACE = 15 * 60


def _retire_merge_survivors(conn: sqlite3.Connection,
                            authoritative: set[str] | frozenset[str] = frozenset()) -> None:
    """Remove device rows that exist only because the first-dot rule merged
    other names into them.

    Two vSphere hosts added by address were one hypervisor "192" before
    #98. After the upgrade the source reports them under their own names
    again, but nothing deletes "192" (vSphere never retires hosts), so it
    stays on the map beside them. A row is such a survivor when no alias
    points at it any more, its name is the first label of live devices
    whose canonical name is something else, and its own source has kept
    reporting those devices for SURVIVOR_GRACE without reporting it. A
    real device that happens to share the first label is reported by its
    source every poll and never qualifies. What was keyed by its name goes
    to the device it most plausibly was (pick_heir: the only member, or the
    one with its address) or, with no such device, is dropped."""
    members: dict[str, list[sqlite3.Row]] = {}
    for r in conn.execute("SELECT * FROM devices").fetchall():
        first = _first_label(r["name"])
        if first != canonical_name(r["name"]):
            members.setdefault(first, []).append(r)
    if not members:
        return
    for c in conn.execute(
            f"SELECT * FROM devices WHERE name IN ({','.join('?' * len(members))})",
            sorted(members)).fetchall():
        if c["name"] in authoritative or c["source"] in ("inference", "declared") or conn.execute(
                "SELECT 1 FROM aliases WHERE canonical = ?", (c["name"],)).fetchone():
            continue
        same = [m for m in members[c["name"]] if m["source"] == c["source"]]
        if not same or (c["last_seen"] or 0) > \
                min(m["last_seen"] or 0 for m in same) - SURVIVOR_GRACE:
            continue
        retire_name(conn, c["name"], pick_heir(
            c["mgmt_ip"], [(m["name"], m["mgmt_ip"]) for m in same]))
        conn.execute("DELETE FROM devices WHERE id = ?", (c["id"],))
        conn.execute("DELETE FROM interfaces WHERE device_id = ?", (c["id"],))


# A port that LibreNMS stops listing is dropped (#485) once one unlisted
# run, the collections of its device in a row that left it out, lasted
# both of these. A switch's SNMP agent can answer with another naming
# scheme for a while (GigabitEthernet1/1/3 for ethernet1/1/3), and its real
# ports go unlisted for as long: a run that outlasts such a spell, a night
# included, keeps what only their rows hold (the speed a down port last
# ran at, #298, its last change, #468). Meanwhile the device page and MCP
# mark the row as not seen recently (device_view.port_stale), so the wait
# costs a muted row, not a wrong one.
#
# A day, from the run's first collection to its latest, as HINT_TTL
# gives intermittent evidence. Only time that collections saw counts: a gap
# between two of them longer than UNLISTED_GAP_MAX or two poll intervals
# (patchbay stopped, LibreNMS failing, a clock that jumped forward), a
# clock that ran back, and a collection that didn't list the device or
# held it (collectors.librenms.UNPOLLED_STATE_KEY: its ports request
# failed or named none, or LibreNMS isn't polling it) each restart the run.
# The first poll after an outage, or after a held spell, drops nothing.
UNREPORTED_PORT_GRACE = 24 * 3600
# ...and 288 collections, a day at the default 5-minute interval. The clock
# can lie within the gap bound: each step forward under an hour adds
# itself to the run. With both, neither the clock nor a burst of polls
# drops a port before a day of polls at the default interval. At a faster
# interval the day binds, and at a slower one the count, which only keeps
# a muted row longer.
UNREPORTED_PORT_POLLS = 288
# the longest gap between two collections that a run counts, unless two
# poll intervals are longer
UNLISTED_GAP_MAX = 3600
# the interfaces columns that hold a port's unlisted run
UNLISTED_RUN = ("unlisted_since", "unlisted_at", "unlisted_polls")


def unlisted_gap_max(interval: float) -> float:
    """The longest gap between two collections that an unlisted run
    counts, at poll interval `interval` (seconds)."""
    return max(UNLISTED_GAP_MAX, 2 * interval)


def _latest_listing(conn: sqlite3.Connection) -> tuple[float, set[str], float] | None:
    """The latest LibreNMS collection (collectors.librenms.UNPOLLED_STATE_KEY):
    the librenms_seen it stamped, the device names whose ports it didn't
    list or LibreNMS didn't refresh, as reported and canonical (the name a
    device row merges under, _identity_key), and the poll interval then.
    None before the first one, or when unreadable."""
    from .collectors.librenms import UNPOLLED_STATE_KEY
    from .config import POLL_INTERVAL_DEFAULT
    try:
        state = json.loads(db.get_state(conn, UNPOLLED_STATE_KEY) or "null")
    except ValueError:
        return None
    if not isinstance(state, dict) or not isinstance(state.get("at"), (int, float)) \
            or not isinstance(state.get("unpolled"), list):
        return None
    interval = state.get("interval")
    if isinstance(interval, bool) or not isinstance(interval, (int, float)) \
            or not interval > 0:
        interval = POLL_INTERVAL_DEFAULT
    return (float(state["at"]),
            {m for n in state["unpolled"] if isinstance(n, str)
             for m in (n, canonical_name(n))},
            float(interval))


def _cable_ends(conn: sqlite3.Connection) -> set[tuple[str, str]]:
    """The ports at either end of a cable that link-down watches: a stated
    links row (LinkSources.stated) or a known cable (#79) that
    the operator hasn't retired."""
    ends: set[tuple[str, str]] = set()
    stated = link_sources.read(conn).stated
    for r in conn.execute(
            "SELECT a_device, a_interface, b_device, b_interface FROM links "
            f"WHERE source IN ({marks(stated)}) UNION ALL "
            "SELECT a_device, a_interface, b_device, b_interface FROM known_cables "
            "WHERE retired_at IS NULL", stated):
        ends.update(((r[0], r[1]), (r[2], r[3])))
    return ends


def _drop_unreported_librenms_ports(conn: sqlite3.Connection) -> int:
    """Drop the ports LibreNMS no longer lists (#485). The collector stamps
    every port one collection lists with the same librenms_seen, so a
    device whose newest librenms_seen is the latest collection's was
    listed by it, and a row of it with an older one was left out. Only a
    row that only LibreNMS has reported (others_seen null) has a run:
    each collection that lists its device without it adds one poll, and
    the time since the one before, to its run (unlisted_since,
    unlisted_at, unlisted_polls), or restarts it (see
    UNREPORTED_PORT_GRACE). A collection that lists it ends the run
    (db.upsert_interface), and one that holds its device, or doesn't list
    it, stops it. Each normalize reads the latest collection, and counts it
    once. The row goes once its run lasted UNREPORTED_PORT_GRACE and
    UNREPORTED_PORT_POLLS, unless it is an end of a cable that link-down
    watches (_cable_ends): a cable to a port that the device lost, such as
    a dead stack member's, is still down, and its record keeps the row
    until the operator retires or undeclares the cable, or it ages out. A
    database whose last collection predates #485, or whose record of it
    is unreadable, loses nothing. Everything else about a port is keyed by
    its (device, name), not by this row, and stays. Returns the number of
    rows dropped."""
    latest = _latest_listing(conn)
    if latest is None:
        return 0
    at, held, interval = latest
    gap_max = unlisted_gap_max(interval)
    listed = dict(conn.execute(
        "SELECT device_id, MAX(librenms_seen) FROM interfaces GROUP BY device_id"
    ).fetchall())
    stopped: list[int] = []
    runs: list[tuple[float, float, int, int]] = []
    due = []
    for r in conn.execute(
            "SELECT i.id, i.device_id, d.name AS dev, i.name, i.librenms_seen, "
            "i.unlisted_since, i.unlisted_at, i.unlisted_polls "
            "FROM interfaces i JOIN devices d ON d.id = i.device_id "
            "WHERE i.others_seen IS NULL AND i.librenms_seen IS NOT NULL").fetchall():
        since, last, polls = r["unlisted_since"], r["unlisted_at"], r["unlisted_polls"]
        if (listed.get(r["device_id"]) != at or r["dev"] in held
                or canonical_name(r["dev"]) in held):
            # what the latest collection left out of this device says
            # nothing: it didn't list it, or held it
            if since is not None or last is not None or polls is not None:
                stopped.append(r["id"])
            continue
        if r["librenms_seen"] >= at:
            continue   # listed: its run ended
        if last != at or since is None:   # a collection the run hasn't counted
            if since is None or last is None or not 0 < at - last <= gap_max:
                since, polls = at, 1
            else:
                polls = (polls or 0) + 1
            runs.append((since, at, polls, r["id"]))
        if (polls or 0) >= UNREPORTED_PORT_POLLS and at - since >= UNREPORTED_PORT_GRACE:
            due.append(r)
    conn.executemany("UPDATE interfaces SET unlisted_since = NULL, unlisted_at = NULL, "
                     "unlisted_polls = NULL WHERE id = ?", [(i,) for i in stopped])
    conn.executemany("UPDATE interfaces SET unlisted_since = ?, unlisted_at = ?, "
                     "unlisted_polls = ? WHERE id = ?", runs)
    cables = _cable_ends(conn) if due else set()
    gone = [r for r in due if (r["dev"], r["name"]) not in cables]
    if gone:
        conn.executemany("DELETE FROM interfaces WHERE id = ?", [(r["id"],) for r in gone])
        # names come from the network: repr keeps one from forging a line
        log.info("dropped %d port(s) LibreNMS no longer lists: %s", len(gone),
                 ", ".join(repr(f"{r['dev']}:{r['name']}") for r in gone[:20]))
    return len(gone)


# A port at an end of a cable that link-down watches keeps its row (#485),
# so a port its device lost while its last status was up kept refreshing
# its cable's last_up and never raised link-down. lost_ports names such a
# port, and link-down counts it as down, once no source has reported it
# for the stale window (DEVICE_STALE_S, when the pages call it not seen)
# and LOST_HOLD_POLLS poll intervals more (#491). The hold is in polls, not
# time: two collections past the window must both have left the port out,
# so neither a naming spell that ends at the first poll past it, nor one
# collection that answered with part of a switch's ports (#302), raises
# the alert.
LOST_HOLD_POLLS = 2


def lost_ports(conn: sqlite3.Connection, settings=None, *,
               now: float | None = None) -> set[tuple[str, str]]:
    """The (device, port) rows whose port the device lost (#491): no
    source has reported it for DEVICE_STALE_S and LOST_HOLD_POLLS poll
    intervals, and a source that is current says it is gone, not merely
    unpolled. What the hold list of #485 holds is never lost:

    - a port only LibreNMS has reported counts once its unlisted run
      (_drop_unreported_librenms_ports), which begins a poll after the
      port's last listing, spans the window and the hold from there, and
      the latest collection, within the gap bound of now, is in that run.
      A failed or empty poll of the device, a device LibreNMS reports down
      or disabled or isn't polling, a gap, or a clock jump stops or
      restarts the run, so none of them makes a port lost;
    - a port another source has reported counts once its last_seen is
      that old, while another port of its device that a source other than
      LibreNMS reported is current (others_seen within DEVICE_STALE_S: that
      source still lists the device, so its list isn't held as a whole;
      a device LibreNMS alone keeps current is not enough, as when the
      UniFi controller forgot the switch or the UniFi source was removed),
      LibreNMS's hold list doesn't name the device, and no other source is
      stale (source_freshness: one whose collection fails can't say what
      is gone). If LibreNMS has reported it too, the latest collection
      must be current and have listed the device without it, as above,
      with the device not held. No per-port record counts these sources'
      collections, so their hold is time alone: after patchbay was stopped
      for longer than the window, a port that the source no longer lists
      counts as lost at the first poll that finds the device's other ports
      current, without the two polls that LibreNMS's run asks for.

    Either way, a stale row whose ifindex a current row of the same device
    carries was renamed, not lost (a device that answers with other port
    names for a while keeps its interface indexes).

    `settings` gives the poll interval and the configured sources; None
    reads the latest LibreNMS collection's interval, else the default."""
    from .attention import DEVICE_STALE_S, source_freshness
    from .collectors.librenms import NAME as LIBRENMS
    from .config import POLL_INTERVAL_DEFAULT

    now = db.now() if now is None else now
    latest = _latest_listing(conn)
    at, held, lnms_interval = latest if latest is not None else (None, set(), None)
    interval = (getattr(settings, "poll_interval", None) or lnms_interval
                or POLL_INTERVAL_DEFAULT)
    window = DEVICE_STALE_S + LOST_HOLD_POLLS * interval
    # LibreNMS's run, in the interval of the collections it counts: it
    # starts at the first collection that left the port out, one poll
    # after the port was last listed, so it spans one poll less
    lnms_step = lnms_interval or interval
    run_window = DEVICE_STALE_S + (LOST_HOLD_POLLS - 1) * lnms_step
    # the latest collection speaks for now only within the gap bound, the
    # same one that restarts an unlisted run
    current = at is not None and now - at <= unlisted_gap_max(lnms_step)
    rows = conn.execute(
        "SELECT d.id AS dev_id, d.name AS dev, i.name AS iface, i.last_seen, "
        "i.ifindex, i.librenms_seen, i.others_seen, i.unlisted_since, i.unlisted_at "
        "FROM interfaces i JOIN devices d ON d.id = i.device_id "
        "WHERE COALESCE(i.last_seen, 0) < ?", (now - DEVICE_STALE_S,)).fetchall()
    if not rows:
        return set()
    listed = dict(conn.execute(
        "SELECT device_id, MAX(librenms_seen) FROM interfaces GROUP BY device_id"
    ).fetchall())
    # devices that a source other than LibreNMS still lists
    fresh_others = {r[0] for r in conn.execute(
        "SELECT DISTINCT device_id FROM interfaces WHERE others_seen >= ?",
        (now - DEVICE_STALE_S,))}
    # (device, ifindex) of the current rows: a stale row that shares one
    # was renamed
    fresh_index = {(r[0], r[1]) for r in conn.execute(
        "SELECT device_id, ifindex FROM interfaces WHERE ifindex IS NOT NULL "
        "AND COALESCE(last_seen, 0) >= ?", (now - DEVICE_STALE_S,))}
    others_fresh: bool | None = None   # read once, only when needed

    def librenms_says_gone(r) -> bool:
        return (current and r["dev"] not in held and canonical_name(r["dev"]) not in held
                and listed.get(r["dev_id"]) == at and (r["librenms_seen"] or 0) < at)

    out: set[tuple[str, str]] = set()
    for r in rows:
        if r["ifindex"] is not None and (r["dev_id"], r["ifindex"]) in fresh_index:
            continue   # renamed: its index lives on under another name
        if r["others_seen"] is None and r["librenms_seen"] is not None:
            since = r["unlisted_since"]
            if (librenms_says_gone(r) and r["unlisted_at"] == at and since is not None
                    and at - since >= run_window):
                out.add((r["dev"], r["iface"]))
            continue
        if (r["last_seen"] or 0) >= now - window:
            continue   # stale, but inside the hold
        if r["dev_id"] not in fresh_others:
            continue   # no other source lists the device now: held, not lost
        if r["dev"] in held or canonical_name(r["dev"]) in held:
            continue   # LibreNMS holds the device (down, not polled, failed)
        if r["librenms_seen"] is not None and not librenms_says_gone(r):
            continue
        if others_fresh is None:
            others_fresh = not any(f.stale for name, f in
                                   source_freshness(conn, settings, now=now).items()
                                   if name != LIBRENMS)
        if others_fresh:
            out.add((r["dev"], r["iface"]))
    return out


def _last_speed_key(r) -> tuple[bool, float]:
    """How much a port row's last speed (#298) counts: patchbay's own
    sighting over a seeded one, then the later sighting."""
    return (r["last_speed_at"] is not None, r["last_speed_at"] or 0.0)


def _merge_group(conn: sqlite3.Connection, rows: list[sqlite3.Row],
                 canon: str, kinds: source_kinds.Kinds) -> None:
    # freshest row within a source wins ties — a stable sort on priority alone
    # would make the OLDEST row primary (rowid order), freezing every field at
    # its first-seen value for devices that re-duplicate each poll
    rows = sorted(rows, key=lambda r: (
        kinds.merge_rank(r["source"]), -(r["last_seen"] or 0)))
    primary, rest = rows[0], rows[1:]

    merged = dict(primary)
    # placeholder values ("generic" OS on ping-only LibreNMS devices, CPU
    # arch as vendor) are not information — don't let them outrank a real
    # value from another source
    JUNK = {"os": {"generic"},
            "vendor": {"amd64", "x86_64", "i386", "generic"}}
    for field, junk in JUNK.items():
        if (merged.get(field) or "").lower() in junk:
            merged[field] = None
    if _is_raw_model_code(merged.get("model")):
        merged["model"] = None
    for r in rest:
        for field in ("mgmt_ip", "vendor", "model", "os", "parent", "serial", "status",
                      "cpus", "mem_bytes"):
            if str(r[field] or "").lower() in JUNK.get(field, set()):
                continue
            if field == "model" and _is_raw_model_code(r[field]):
                continue
            if not merged.get(field) and r[field]:
                merged[field] = r[field]
    # `rows` is strongest first
    r = next((r for r in rows if kinds.kind(r["source"]) in MODEL_KINDS and r["model"]
              and not _is_raw_model_code(r["model"])), None)
    if r is not None:
        merged["model"] = r["model"]
    # a self-reported OS with a version ("opnsense 26.1.11") beats a bare
    # SNMP fingerprint ("freebsd") from a higher-priority source
    if merged.get("os") and not any(c.isdigit() for c in merged["os"]):
        for r in rest:
            v = r["os"]
            if v and any(c.isdigit() for c in v) and v.lower() not in JUNK["os"]:
                merged["os"] = v
                break
    # status is a live fact, not an identity fact: the freshest report wins
    # (a powered-back-on host must not stay 'notResponding' because the
    # stale primary row said so)
    fresh = max((r for r in [primary, *rest] if r["status"]),
                key=lambda r: r["last_seen"] or 0, default=None)
    if fresh is not None:
        merged["status"] = fresh["status"]
    # temperature likewise: freshest reporter wins; a row without one has
    # no opinion, and the write below keeps the old value when nobody does
    fresh_t = max((r for r in [primary, *rest] if r["temperature"] is not None),
                  key=lambda r: r["last_seen"] or 0, default=None)
    merged["temperature"] = fresh_t["temperature"] if fresh_t is not None else None
    # role: prefer any network role over 'vm'/None, and one that a source
    # stated over one that LibreNMS's type only suggests (#681)
    roles = [r for r in rows if r["role"]]
    stated = [r for r in roles if not r["role_guess"]]
    r = next((r for r in stated if r["role"] in NETWORK_ROLES), None)
    if r is None and all(s["role"] in db.WEAK_ROLES for s in stated):
        r = next((r for r in roles if r["role_guess"]), None)
    if r is None:
        r = next(iter(stated), None)
    merged["role"], merged["role_guess"] = (
        (r["role"], r["role_guess"]) if r is not None else (None, None))

    # retire duplicates first — one of them may already hold the canonical name
    for r in rest:
        conn.execute("UPDATE OR IGNORE interfaces SET device_id=? WHERE device_id=?",
                     (primary["id"], r["id"]))
        # collisions (same port name on both rows) survive on the duplicate.
        # Identity facts (addresses, MAC, ifindex, description) fill any gap
        # in the primary whatever their age — a device that re-duplicates
        # every poll (LibreNMS naming it by FQDN) would otherwise lose the
        # addresses only another collector writes the moment that collector
        # is skipped or fails. Liveness (status, speed, rates) follows
        # freshness: the newer poll's word wins, an older one has no say.
        for dup in conn.execute(
                "SELECT * FROM interfaces WHERE device_id=?", (r["id"],)).fetchall():
            cur = conn.execute(
                "SELECT * FROM interfaces WHERE device_id=? AND name=?",
                (primary["id"], dup["name"])).fetchone()
            if cur is None:
                continue
            fresher = (dup["last_seen"] or 0) >= (cur["last_seen"] or 0)
            # a port's rated speed (#298) is a fact about the port, not its
            # present state: it folds like identity
            fields = {f: dup[f] for f in ("ifindex", "mac", "description", "ip", "ip6",
                                          "rated_speed_bps")
                      if dup[f] is not None and (fresher or cur[f] is None)}
            # who reported the port (#485) is a fact about it, like
            # identity: each row's latest word, whatever its age. A row any
            # other source reported stays another source's.
            for f in ("librenms_seen", "others_seen"):
                if dup[f] is not None and (cur[f] is None or dup[f] > cur[f]):
                    fields[f] = dup[f]
            # ...and its unlisted run follows the row that LibreNMS's
            # latest word wrote: one that listed it ends the other's run,
            # and of two that the same collection wrote, the shorter run
            # stands
            dl, cl = dup["librenms_seen"], cur["librenms_seen"]
            if dl is not None and (cl is None or dl > cl or (
                    dl == cl and (dup["unlisted_polls"] or 0) < (cur["unlisted_polls"] or 0))):
                fields.update({f: dup[f] for f in UNLISTED_RUN})
            # its last speed too, but patchbay's own sighting (last_speed_at
            # set) beats a source's word (ifSpeed_prev, which only seeds a
            # gap), whichever row is fresher; of two sightings, the later
            if dup["last_speed_bps"] is not None and (
                    cur["last_speed_bps"] is None
                    or _last_speed_key(dup) > _last_speed_key(cur)):
                fields["last_speed_bps"] = dup["last_speed_bps"]
                fields["last_speed_at"] = dup["last_speed_at"]
            if fresher:
                fields.update({f: dup[f] for f in ("admin_status", "oper_status",
                                                   "speed_bps", "in_bps", "out_bps",
                                                   "last_change")
                               if dup[f] is not None})
                # the port was reported this recently: without this, a port
                # that only the duplicate reports keeps the time of the first
                # merge forever, and drift stops counting its address
                if dup["last_seen"] is not None:
                    fields["last_seen"] = dup["last_seen"]
            if fields:
                conn.execute(
                    "UPDATE interfaces SET " + ", ".join(f"{f}=?" for f in fields)
                    + " WHERE device_id=? AND name=?",
                    (*fields.values(), primary["id"], dup["name"]))
        conn.execute("DELETE FROM interfaces WHERE device_id=?", (r["id"],))
        conn.execute("DELETE FROM devices WHERE id=?", (r["id"],))
    conn.execute(
        "UPDATE devices SET name=?, mgmt_ip=?, vendor=?, model=?, os=?, role=?, role_guess=?, "
        "status=?, parent=?, serial=?, cpus=?, mem_bytes=?, "
        "temperature=COALESCE(?, temperature), last_seen=? WHERE id=?",
        (canon, merged.get("mgmt_ip"), merged.get("vendor"), merged.get("model"),
         merged.get("os"), merged.get("role"), merged.get("role_guess"), merged.get("status"),
         merged.get("parent"), merged.get("serial"), merged.get("cpus"),
         merged.get("mem_bytes"), merged.get("temperature"),
         max((r["last_seen"] or 0) for r in rows), primary["id"]),
    )
    for r in [primary, *rest]:
        if r["name"] != canon:
            _set_alias(conn, r["name"], canon, db.ALIAS_MERGE)


def _set_alias(conn: sqlite3.Connection, alias: str, canonical: str, kind: str) -> None:
    """Store alias -> canonical as a merge or seed row, over any row for
    that alias (db.ALIAS_KINDS)."""
    conn.execute("INSERT OR REPLACE INTO aliases (alias, canonical, kind) "
                 "VALUES (?, ?, ?)", (alias, canonical, kind))


def _merge_authoritative_aliases(conn: sqlite3.Connection,
                                 authoritative: set[str],
                                 targets: dict[str, str],
                                 kinds: source_kinds.Kinds) -> None:
    """Hard-merge devices whose names an authoritative alias names (#760).
    The aliased row is folded into the canonical one, interfaces and fields
    included, and the alias stays a seed row so removing the setting lets
    the source's own row return on the next poll."""
    if not authoritative:
        return
    alias_map = dict(conn.execute("SELECT alias, canonical FROM aliases"))

    def resolve(name: str) -> str:
        seen: set[str] = set()
        while name in alias_map and name not in seen:
            seen.add(name)
            name = alias_map[name]
        return name

    for alias in sorted(authoritative):
        canon = resolve(alias)
        if canon == alias:
            continue
        rows = {r["name"]: r for r in conn.execute(
            "SELECT * FROM devices WHERE name IN (?, ?)", (alias, canon)).fetchall()}
        if alias in rows and canon in rows:
            _merge_group(conn, [rows[canon], rows[alias]], canon, kinds)
        _set_alias(conn, alias, targets.get(alias, canon), db.ALIAS_SEED)


def _alias_serials(conn: sqlite3.Connection) -> None:
    """Serials are aliases too, but only while exactly one device holds
    one: two that share it would leave the alias on whichever row came
    last (#548), and one no device reports any more would keep naming the
    device it last did (#562). A serial row is written only where no merge
    or seed row has the serial's text, and only serial rows are deleted."""
    holders: dict[str, list[str]] = {}
    for serial, name in conn.execute(
            "SELECT serial, name FROM devices WHERE serial IS NOT NULL").fetchall():
        holders.setdefault(serial, []).append(name)
    for alias, in conn.execute("SELECT alias FROM aliases WHERE kind = ?",
                               (db.ALIAS_SERIAL,)).fetchall():
        if len(holders.get(alias, ())) != 1:
            conn.execute("DELETE FROM aliases WHERE alias = ? AND kind = ?",
                         (alias, db.ALIAS_SERIAL))
    for serial, names in holders.items():
        if len(names) == 1:
            conn.execute(
                "INSERT INTO aliases (alias, canonical, kind) VALUES (?, ?, ?) "
                "ON CONFLICT (alias) DO UPDATE SET canonical = excluded.canonical "
                "WHERE aliases.kind = excluded.kind",
                (serial, names[0], db.ALIAS_SERIAL))


def _rename_refs(conn: sqlite3.Connection) -> None:
    """Point name-based references (links, endpoints, parents) at canonical names."""
    _alias_serials(conn)
    alias_map = dict(conn.execute("SELECT alias, canonical FROM aliases").fetchall())
    # collapse chains (old -> mid, mid -> new) so a rewrite can't depend on
    # dict iteration order and strand references at an intermediate name
    def resolve(name: str) -> str:
        seen: set[str] = set()
        while name in alias_map and name not in seen:
            seen.add(name)
            name = alias_map[name]
        return name

    alias_map = {a: resolve(c) for a, c in alias_map.items()}
    for alias, canon in alias_map.items():
        if alias == canon:  # an identity row would delete the device's own rows
            continue
        for col in ("a_device", "b_device"):
            for r in conn.execute(f"SELECT id FROM links WHERE {col} = ?",
                                  (alias,)).fetchall():
                _rewrite_link_field(conn, r["id"], col, canon)
        conn.execute("UPDATE endpoints SET device=? WHERE device=?", (canon, alias))
        conn.execute("UPDATE devices SET parent=? WHERE parent=?", (canon, alias))
        conn.execute("UPDATE OR IGNORE device_vlans SET device=? WHERE device=?", (canon, alias))
        conn.execute("DELETE FROM device_vlans WHERE device=?", (alias,))
        conn.execute("UPDATE OR IGNORE port_vlans SET device=? WHERE device=?", (canon, alias))
        conn.execute("DELETE FROM port_vlans WHERE device=?", (alias,))
        # fdb feeds the entire inference pass — a raw sysName here poisons
        # unmanaged-switch inference and invents alias<->canonical self-links
        conn.execute("UPDATE OR IGNORE fdb SET device=? WHERE device=?", (canon, alias))
        conn.execute("DELETE FROM fdb WHERE device=?", (alias,))
        conn.execute("UPDATE rate_history SET device=? WHERE device=?", (canon, alias))
        conn.execute("UPDATE OR IGNORE positions SET name=? WHERE name=?", (canon, alias))
        conn.execute("DELETE FROM positions WHERE name=?", (alias,))
        # routes feed the routed view's WAN lookup, port_roles the mirror
        # labels, config_revisions the /configs history — a rename that
        # missed any of them silently broke that feature for the device
        conn.execute("UPDATE OR IGNORE routes SET device=? WHERE device=?", (canon, alias))
        conn.execute("DELETE FROM routes WHERE device=?", (alias,))
        conn.execute("UPDATE OR IGNORE port_roles SET device=? WHERE device=?", (canon, alias))
        conn.execute("DELETE FROM port_roles WHERE device=?", (alias,))
        # the backup time of the config those rows came from goes with them;
        # a node's row under the alias is the one its collector just wrote
        conn.execute("DELETE FROM config_backups WHERE device = ? AND EXISTS ("
                     "SELECT 1 FROM config_backups a WHERE a.device = ? "
                     "AND a.source = config_backups.source AND a.node = config_backups.node)",
                     (canon, alias))
        conn.execute("UPDATE config_backups SET device=? WHERE device=?", (canon, alias))
        conn.execute("UPDATE config_revisions SET device=? WHERE device=?", (canon, alias))
        conn.execute("UPDATE OR IGNORE tunnels SET device=? WHERE device=?", (canon, alias))
        conn.execute("DELETE FROM tunnels WHERE device=?", (alias,))
    # A discovered far end can carry a spelling no device row ever had, so
    # no alias exists for it: a switch's LLDP names its neighbor
    # "SW2.example.net" while every collector calls that device "sw2". Such
    # an end resolves by the same rule devices merge by, canonical_name,
    # which keeps IP-named and version-named ends whole.
    devices = {r[0] for r in conn.execute("SELECT name FROM devices")}
    for col in ("a_device", "b_device"):
        for r in conn.execute(f"SELECT id, {col} AS end_ FROM links").fetchall():
            if r["end_"] in devices:
                continue
            canon = canonical_name(r["end_"])
            if canon != r["end_"] and canon in devices:
                _rewrite_link_field(conn, r["id"], col, canon)
    # pass-through ends resolve as link ends do
    def renamed(name: str) -> str:
        if name in alias_map:
            return alias_map[name]
        canon = canonical_name(name)
        return canon if name not in devices and canon in devices else name

    passthroughs.rename(conn, renamed)
    passed_on.rename(conn, renamed)
    # known cables are name-keyed too: a rename that missed them would hold
    # a link-down alert on a name no port answers to, until it aged out
    known_cables.rename(conn, lambda n: alias_map.get(n, n))
    authoritative.rename(conn, renamed)
    # renames can flip a row out of upsert_link's sorted orientation, hiding
    # it from the UNIQUE constraint and from pair-keyed deletes — restore it.
    # A collision with an already-sorted twin merges timestamps (same rule
    # as _rewrite_link_field below): the flipped row is the FRESH sighting,
    # re-reported every poll under the alias, and discarding its last_seen
    # left the twin frozen until the TTL expired a live link (#37).
    for r in conn.execute("SELECT * FROM links").fetchall():
        a = (r["a_device"], r["a_interface"])
        b = (r["b_device"], r["b_interface"])
        if a > b:
            twin = conn.execute(
                "SELECT id FROM links WHERE a_device=? AND a_interface=? "
                "AND b_device=? AND b_interface=? AND source=? AND id != ?",
                (*b, *a, r["source"], r["id"])).fetchone()
            if twin:
                conn.execute(
                    "UPDATE links SET last_seen = MAX(COALESCE(last_seen, 0), ?) "
                    "WHERE id = ?", (r["last_seen"] or 0, twin["id"]))
                conn.execute("DELETE FROM links WHERE id = ?", (r["id"],))
            else:
                conn.execute(
                    "UPDATE links SET a_device=?, a_interface=?, "
                    "b_device=?, b_interface=? WHERE id=?", (*b, *a, r["id"]))


def _rewrite_link_field(conn: sqlite3.Connection, link_id: int,
                        column: str, value: str) -> None:
    """Set one column on one link row, folding into an existing twin instead
    of colliding with it.

    Freshness has to survive the rewrite. A source that names a device by FQDN
    re-inserts its row every poll; renaming it to the canonical name hits the
    already-present canonical row, so a plain UPDATE OR IGNORE + DELETE threw
    the fresh sighting away and left the survivor's last_seen frozen at its
    creation — until the TTL expired a link that was being reported the whole
    time. The survivor must inherit the newer timestamp."""
    row = conn.execute("SELECT * FROM links WHERE id = ?", (link_id,)).fetchone()
    if row is None or row[column] == value:
        return
    ends = {k: row[k] for k in ("a_device", "a_interface", "b_device", "b_interface")}
    ends[column] = value
    twin = conn.execute(
        "SELECT id FROM links WHERE a_device=? AND a_interface=? AND b_device=? "
        "AND b_interface=? AND source=? AND id != ?",
        (*ends.values(), row["source"], link_id)).fetchone()
    if twin:
        conn.execute(
            "UPDATE links SET last_seen = MAX(COALESCE(last_seen, 0), ?) WHERE id = ?",
            (row["last_seen"] or 0, twin["id"]))
        conn.execute("DELETE FROM links WHERE id = ?", (link_id,))
    else:
        conn.execute(f"UPDATE links SET {column} = ? WHERE id = ?", (value, link_id))


def _demote_kernel_link_ends(conn: sqlite3.Connection) -> None:
    """No cable ends on a vSwitch-backed kernel port (vmk0, vswif0, a VM's
    'Network adapter 1'): a switch does learn those MACs, but the physical far
    end is the host's pnic, which this evidence doesn't identify. Rewriting
    such an end to '?' keeps the map honest and collapses several kernel ports
    riding one uplink into a single cable."""
    from .ports import port_kind

    for r in conn.execute("SELECT * FROM links").fetchall():
        for ifcol in ("a_interface", "b_interface"):
            if port_kind(r[ifcol]) != "kernel":
                continue
            _rewrite_link_field(conn, r["id"], ifcol, "?")


def _fuse_links(conn: sqlite3.Connection) -> None:
    """Fuse rows that describe the SAME cable (each side seen from one end,
    the other end '?'). Rows whose known ports differ on either side are
    parallel links between the same pair — keep them apart."""
    rows = conn.execute("SELECT * FROM links").fetchall()
    by_pair: dict[tuple[str, str, str], list[sqlite3.Row]] = {}
    for r in rows:
        key = (*sorted([r["a_device"], r["b_device"]]), r["source"])
        by_pair.setdefault(key, []).append(r)

    def compat(x: str, y: str) -> bool:
        return x == "?" or y == "?" or x == y

    for (da, db_, source), group in by_pair.items():
        if len(group) < 2 or da == db_:
            continue
        merged: list[dict] = []
        for r in group:
            ifs = {r["a_device"]: r["a_interface"], r["b_device"]: r["b_interface"]}
            for m in merged:
                if compat(m["da_if"], ifs[da]) and compat(m["db_if"], ifs[db_]):
                    m["da_if"] = ifs[da] if m["da_if"] == "?" else m["da_if"]
                    m["db_if"] = ifs[db_] if m["db_if"] == "?" else m["db_if"]
                    m["fresh"] = max(m["fresh"], r["last_seen"] or 0)
                    m["drop"].append(r["id"])
                    break
            else:
                merged.append({"da_if": ifs[da], "db_if": ifs[db_],
                               "fresh": r["last_seen"] or 0,
                               "keep": r["id"], "drop": []})
        for m in merged:
            # delete the fused-away rows first: one of them may already sit
            # in the exact canonical orientation the UPDATE is about to claim
            for rid in m["drop"]:
                conn.execute("DELETE FROM links WHERE id=?", (rid,))
            # the fused row inherits the group's freshest sighting — evidence
            # for this cable was just seen, whichever row carried it
            conn.execute(
                "UPDATE links SET a_device=?, a_interface=?, b_device=?, b_interface=?, "
                "last_seen=MAX(COALESCE(last_seen, 0), ?) "
                "WHERE id=?", (da, m["da_if"], db_, m["db_if"], m["fresh"], m["keep"]))


def _fill_single_port_links(conn: sqlite3.Connection) -> None:
    """A '?' link end on a device with exactly one physical port is that port."""
    from .ports import port_kind

    for side_dev, side_if in (("a_device", "a_interface"), ("b_device", "b_interface")):
        rows = conn.execute(
            f"SELECT id, {side_dev} AS dev FROM links WHERE {side_if} = '?'").fetchall()
        for r in rows:
            names = [x[0] for x in conn.execute(
                "SELECT i.name FROM interfaces i JOIN devices d ON d.id = i.device_id "
                "WHERE d.name = ?", (r["dev"],)).fetchall()]
            physical = [n for n in names if port_kind(n) == "physical"]
            if len(physical) == 1:
                _rewrite_link_field(conn, r["id"], side_if, physical[0])


UNMANAGED_MAC_THRESHOLD = 3  # >=N MACs on a non-LLDP port => something's hanging there


def canon_mac(mac: str) -> str:
    return "".join(c for c in (mac or "").lower() if c in "0123456789abcdef")


def real_mac(stored: str | None) -> str | None:
    """A MAC in canonical hex; None for a placeholder or anything else that
    names no one adapter."""
    m = canon_mac(stored or "")
    return m if len(m) == 12 and m not in ("0" * 12, "f" * 12) else None


def _monitor_ports(conn: sqlite3.Connection) -> set[tuple[str, str]]:
    """Ports configured as a mirror/SPAN destination."""
    return {(r["device"], r["interface"]) for r in conn.execute(
        "SELECT device, interface FROM port_roles WHERE role = 'monitor-dst'")}


# Why a port's MAC table isn't evidence of where a MAC lives (residue_ports)
PORT_DOWN = "port_down"
MIRROR_PORT = "mirror_port"


def residue_ports(conn: sqlite3.Connection) -> dict[tuple[str, str], str]:
    """Switch ports whose MAC-table entries say nothing about where a MAC
    lives, as {(device, port): why}. Endpoint placement ignores entries on
    them, and `find` marks them, so the two read one rule.

    PORT_DOWN: a MAC table is only evidence while the port is up. Entries
    on a down port are residue that hasn't aged out yet, and inferring from
    them makes the map inconsistent: one powered-off host's cable shows up
    because its residue happens to resolve while an identical cable next to
    it doesn't.

    MIRROR_PORT: a SPAN destination transmits copies of OTHER ports'
    traffic. Any MAC that shows up there belongs somewhere else in the
    fabric, so inferring from it would hang a phantom switch (or a wrong
    uplink) off the probe port."""
    ports = {(r["dev"], r["iface"]): PORT_DOWN for r in conn.execute(
        "SELECT d.name AS dev, i.name AS iface FROM interfaces i "
        "JOIN devices d ON d.id = i.device_id WHERE LOWER(i.oper_status) = 'down'")}
    for port in _monitor_ports(conn):
        ports.setdefault(port, MIRROR_PORT)
    return ports


# A MAC in SQL as canon_mac spells it, for filtering in the query
_HEX_SQL = "replace(replace(replace(lower({}), ':', ''), '-', ''), '.', '')"


# A source reads a switch's MAC table in one go: an entry last seen this much
# before the latest one from the same switch wasn't in the latest read
SAME_READ_S = 600


class MacEntries:
    """The `fdb` rows as evidence of where a MAC is now (#569). LibreNMS keeps
    an entry for days after the switch dropped it and only `seen_at` tells,
    so each (device, interface, MAC) has the time a read last found it.

    `age` runs to the latest read of the same switch, never to now: a switch
    that isn't read ages nothing, and a source whose times lack a zone can't
    shift it. An entry without a time is its source's current list: age 0."""

    def __init__(self, conn: sqlite3.Connection, macs: set[str] | None = None):
        read: dict[str, float] = {}
        for r in conn.execute("SELECT device, MAX(seen_at) AS at FROM fdb GROUP BY device"):
            if (at := _epoch(r["at"])) is not None:
                read[r["device"]] = at
        where, args = "1", ()
        if macs is not None:
            where = f"{_HEX_SQL.format('mac')} IN ({','.join('?' * len(macs))})"
            args = tuple(sorted(macs))
        # canonical MAC -> {(device, interface): when it was last found}
        self.at: dict[str, dict[tuple[str, str], float | None]] = {}
        for r in conn.execute("SELECT device, interface, mac, seen_at FROM fdb "
                              f"WHERE {where}", args):
            ports = self.at.setdefault(canon_mac(r["mac"]), {})
            port, at = (r["device"], r["interface"]), _epoch(r["seen_at"])
            # one row per VLAN and source: the newest speaks for the port
            old = ports.get(port, 0.0)
            ports[port] = None if at is None or old is None else max(at, old)
        self.read = read
        self._now: dict[tuple[str, str], set[str]] | None = None

    def age(self, mac: str, port: tuple[str, str]) -> float:
        at = self.at[canon_mac(mac)][port]
        return 0.0 if at is None else max(0.0, self.read.get(port[0], at) - at)

    def leads_to(self, port: tuple[str, str], dev: str) -> bool:
        """Whether a port of another switch is its way to `dev`, by what the
        two latest reads share, for switches that no LLDP and no known MAC
        connects: the port learns some MAC that `dev` has on a port facing
        away from that switch. A port of `dev` faces the switch if it learns
        a MAC that the switch has on its other ports."""
        if self._now is None:
            self._now = {}
            for mac, ports in self.at.items():
                for p in ports:
                    if self.age(mac, p) <= SAME_READ_S:
                        self._now.setdefault(p, set()).add(mac)
        near = self._now.get(port, set())
        beside = set().union(*(m for p, m in self._now.items()
                               if p[0] == port[0] and p != port))
        return any(m & near and not m & beside
                   for p, m in self._now.items() if p[0] == dev)

    def superseded(self, mac: str, port: tuple[str, str], *,
                   residue: set[tuple[str, str]] | dict, gone: set[str],
                   elsewhere: Callable[[tuple[str, str], str], bool]) -> bool:
        """Whether a read has found the MAC on another port since it was last
        found on this one: the switch's latest read lacks it here (or the
        switch is gone, so nobody reads it), and another port's latest read,
        a later one, has it. A port of the same switch always counts. One of
        another switch may be the uplink toward this one, which confirms the
        entry: `elsewhere(port, device)` says it isn't."""
        ports = self.at[canon_mac(mac)]
        at = ports[port]
        if at is None or (port[0] not in gone and self.age(mac, port) <= SAME_READ_S):
            return False
        return any(
            q != port and q not in residue and q[0] not in gone
            and self.age(mac, q) <= SAME_READ_S
            and (t is None or t > at + SAME_READ_S)
            and (q[0] == port[0] or elsewhere(q, port[0]))
            for q, t in ports.items())


def _epoch(iso: str | None) -> float | None:
    try:
        return datetime.fromisoformat(iso).timestamp()
    except (TypeError, ValueError, OverflowError):
        return None


def _gone_devices(conn: sqlite3.Connection) -> set[str]:
    from .device_view import device_gone    # deferred: it reads this module

    return {r["name"] for r in conn.execute("SELECT name, status, last_seen FROM devices")
            if device_gone(r)}


def moved_placements(conn: sqlite3.Connection, *,
                     macs: set[str] | None = None,
                     residue: set[tuple[str, str]] | None = None,
                     ) -> set[tuple[str, str, str]]:
    """Endpoint placements the placed switch's own MAC table contradicts,
    as {(mac, device, interface)} with each row's values as stored: the
    switch learns the MAC now, but only on other ports. The normalizer
    withdraws these, and `find` marks them stale, so the two read one rule.
    `macs` (canonical hex) limits the answer to those MACs; `residue`
    passes in residue_ports when the caller already has it.

    Only a placement on one of the device's own interfaces counts: an AP
    client's row names its SSID where a port would be, and the AP learning
    the client on its uplink says nothing about it. Entries on down and
    mirror ports (residue_ports) are no sighting either way.

    One MAC-table source per switch: the rule assumes the switch's entries
    and the placed port use one set of port names. A switch that two
    sources read can carry two names for one port (a controller's label
    such as "Desk" where SNMP says "0/5"), so a MAC "on another port" may
    be on the same one. A switch whose fdb rows come from more than one
    source contradicts nothing.

    A host behind an unmanaged switch sits on that switch's feeding ports:
    the feeding switch's table speaks for it.

    A switch that no longer lists the MAC at all contradicts nothing: an
    idle or powered-off host ages out of a switch table in minutes, and
    ENDPOINT_TTL deliberately keeps it on the map for a week. An entry its
    source still lists, but no read has found for that long, ends the
    placement too, and one that a later read supersedes on another port of
    the switch no longer holds it (#569)."""
    if residue is None:
        residue = set(residue_ports(conn))
    mac_in, args = "1", ()
    if macs is not None:
        if not macs:
            return set()
        macs = {canon_mac(m) for m in macs}
        mac_in = f"{_HEX_SQL.format('mac')} IN ({','.join('?' * len(macs))})"
        args = tuple(sorted(macs))
    mixed = {r[0] for r in conn.execute(
        "SELECT device FROM fdb GROUP BY device HAVING COUNT(DISTINCT source) > 1")}
    entries = MacEntries(conn, macs)
    learned: dict[tuple[str, str], set[str]] = {}   # (device, mac) -> ports
    for mac, ports in entries.at.items():
        for port in ports:
            dev, iface = port
            if dev in mixed or port in residue:
                continue
            on = learned.setdefault((dev, mac), set())
            if entries.age(mac, port) <= ENDPOINT_TTL and not entries.superseded(
                    mac, port, residue=residue, gone=set(),
                    elsewhere=lambda q, device: False):
                on.add(iface)
    if not learned:
        return set()
    own_ports = {(r["dev"], r["iface"]) for r in conn.execute(
        "SELECT d.name AS dev, i.name AS iface FROM interfaces i "
        "JOIN devices d ON d.id = i.device_id")}
    feeds = feeding_ports(conn)
    through = passthroughs.switch_ports(conn)
    moved = set()
    for r in conn.execute(
            "SELECT mac, device, interface FROM endpoints WHERE device IS NOT NULL "
            f"AND interface IS NOT NULL AND {mac_in}", args):
        at = (r["device"], r["interface"])
        via = through.get((r["mac"], *at))
        placed = {via} if via else {at} if at in own_ports else \
            set(feeds.get(r["device"], ())) if r["interface"] == "?" else set()
        mac = canon_mac(r["mac"])
        # the tables that speak for the placement: none, no opinion
        tables = {dev for dev, _ in placed if (dev, mac) in learned}
        if tables and not any(iface in learned.get((dev, mac), ())
                              for dev, iface in placed):
            moved.add((r["mac"], r["device"], r["interface"]))
    return moved


def _withdraw_moved_placements(conn: sqlite3.Connection,
                               residue: set[tuple[str, str]]) -> None:
    """Withdraw every placement its switch now learns only elsewhere
    (moved_placements), whatever the row's source (#164).

    Placement rewrites a moved host's row only where the new evidence is
    conclusive. A move onto a port with a cable (LLDP or declared) gives it
    none: placement skips cabled ports. An address-book source (ARP, DHCP)
    that still sees the host keeps refreshing last_seen and takes over
    `source`, so the old port never aged out and the map kept drawing the
    host, sometimes as an extra cable, where it no longer was.

    A row that holds an address or a name loses its placement and keeps
    those. A bare MAC-table row, with neither, has nothing left to say and
    goes, as it does when a cable claims its port. Neither is moved to the
    cable's far end: a cabled port carries everything behind it, so the far
    end says which way the host is, not which port it's on. Where a switch
    beyond does name the port, placement below writes it."""
    moved = sorted(moved_placements(conn, residue=residue))
    conn.executemany(
        "DELETE FROM endpoints WHERE mac = ? AND device = ? AND interface = ? "
        "AND source = 'fdb' AND ip IS NULL AND hostname IS NULL", moved)
    conn.executemany(
        "UPDATE endpoints SET device = NULL, interface = NULL "
        "WHERE mac = ? AND device = ? AND interface = ?", moved)


def _learned_behind(x: str, macs: set[str], toward_macs: set[str],
                    fdb_at: dict[tuple[str, str], set[str]],
                    clients_of: dict[str, set[str]]) -> bool:
    """Does device x put one of `macs` behind itself? Yes when x's own MAC
    table learned it on a port other than the one facing the asking switch
    (the port where x learned that switch's MACs), or x reports it as its
    own client (an AP's wireless station)."""
    toward = {p for m in toward_macs for p in fdb_at.get((x, m), ())}
    return any(m in clients_of.get(x, ())
               or any(p not in toward for p in fdb_at.get((x, m), ()))
               for m in macs)


def _hung_behind(conn: sqlite3.Connection, ghost: str) -> set[str]:
    """The known devices an inferred switch's links hang behind it."""
    return {r[0] for r in conn.execute(
        "SELECT CASE WHEN a_device = ? THEN b_device ELSE a_device END "
        "FROM links WHERE source = 'fdb-uplink' AND "
        "((a_device = ? AND a_interface = '?') OR (b_device = ? AND b_interface = '?'))",
        (ghost, ghost, ghost))}


def feeding_ports(conn: sqlite3.Connection) -> dict[str, list[tuple[str, str]]]:
    """Each unmanaged switch's feeding ports, (device, interface), read from
    its fdb-inference links, whose '?' end is the unmanaged switch: several
    when the operator gave several ports' switches one name. Read them
    here, not from an `unmanaged@dev:port` name: a switch stored under its
    MAC puts colons on both sides of the port."""
    out: dict[str, list[tuple[str, str]]] = {}
    for r in conn.execute(
            "SELECT "
            "  CASE WHEN a_interface='?' THEN a_device ELSE b_device END AS node, "
            "  CASE WHEN a_interface='?' THEN b_device ELSE a_device END AS dev, "
            "  CASE WHEN a_interface='?' THEN b_interface ELSE a_interface END AS iface "
            "FROM links WHERE source = 'fdb-inference' "
            "AND (a_interface = '?') != (b_interface = '?')"):
        out.setdefault(r["node"], []).append((r["dev"], r["iface"]))
    return out


def holds_name(conn: sqlite3.Connection, name: str) -> sqlite3.Row | None:
    """The device that keeps an unmanaged switch you add from using `name`: its
    `role`, or None when the name is free. Devices are known by name, so a
    switch called "hyp1" would rewrite the hypervisor's row. Another unmanaged
    switch doesn't count: one name on two ports is one switch with two cables."""
    row = conn.execute("SELECT role FROM devices WHERE name = ?", (name,)).fetchone()
    return row if row and row["role"] != "unmanaged-switch" else None


def unmanaged_feeds(conn: sqlite3.Connection) -> dict[str, tuple[str, str]]:
    """One feeding port for each unmanaged switch (see feeding_ports)."""
    return {node: ports[-1] for node, ports in feeding_ports(conn).items()}


def _retract_uplinks(conn: sqlite3.Connection, dev: str, iface: str,
                     keep: str | None) -> None:
    """Withdraw fdb-uplink rows on one switch port that lead anywhere but
    `keep`: the port's MAC table was just read and named its one cable."""
    conn.execute(
        "DELETE FROM links WHERE source = 'fdb-uplink' AND "
        "((a_device = ? AND a_interface = ? AND b_device IS NOT ?) OR "
        " (b_device = ? AND b_interface = ? AND a_device IS NOT ?))",
        (dev, iface, keep, dev, iface, keep))


def _rename_unmanaged(conn: sqlite3.Connection, node: str, new: str | None) -> None:
    """Retire an unmanaged switch's node. Under a `new` name it's the same
    switch: its hosts, its links to known devices, and its place on the map
    move along, and the links keep their age. Without one, its hosts lose
    their placement, and a bare MAC-table row, with no address or name, goes.
    Either way, hosts keep both: the collectors have already run, so nothing
    would write them again before the next poll."""
    if new:
        for r in conn.execute("SELECT * FROM links WHERE source = 'fdb-uplink' "
                              "AND ? IN (a_device, b_device)", (node,)).fetchall():
            a, b = sorted((new, i) if d == node else (d, i) for d, i in (
                (r["a_device"], r["a_interface"]), (r["b_device"], r["b_interface"])))
            conn.execute("UPDATE OR REPLACE links SET a_device = ?, a_interface = ?, "
                         "b_device = ?, b_interface = ? WHERE id = ?", (*a, *b, r["id"]))
        conn.execute("UPDATE endpoints SET device = ? WHERE device = ?", (new, node))
        conn.execute("UPDATE OR IGNORE positions SET name = ? WHERE name = ?", (new, node))
    conn.execute("DELETE FROM endpoints WHERE device = ? AND source = 'fdb' "
                 "AND ip IS NULL AND hostname IS NULL", (node,))
    conn.execute("UPDATE endpoints SET device = NULL, interface = NULL "
                 "WHERE device = ?", (node,))
    conn.execute("DELETE FROM links WHERE a_device = ? OR b_device = ?", (node, node))
    conn.execute("DELETE FROM devices WHERE name = ?", (node,))


def _move_off_guessed_switches(conn: sqlite3.Connection,
                               through: dict, self_macs: set[str]) -> dict:
    """Hosts that an earlier poll hung behind a guessed switch on a port that
    now leads through a pass-through move to its far end, with their age.
    Returns them as passthroughs.record takes them."""
    if not through:
        return {}
    guessed = {r[0] for r in conn.execute(
        "SELECT name FROM devices WHERE source = 'inference'")}
    moved = {}
    for node, ports in feeding_ports(conn).items():
        if node not in guessed or len(ports) != 1 or ports[0] not in through:
            continue
        far = through[ports[0]]
        for r in conn.execute("SELECT mac FROM endpoints WHERE device = ?",
                              (node,)).fetchall():
            if canon_mac(r["mac"]) in self_macs:
                continue
            conn.execute("UPDATE endpoints SET device = ?, interface = ? WHERE mac = ?",
                         (*far, r["mac"]))
            moved[r["mac"]] = (ports[0], far)
    return moved


def _place_endpoints_and_infer(conn: sqlite3.Connection,
                               declared: list[tuple[str | None, str, str]] | None = None,
                               prune_declared: bool = True) -> int:
    """FDB placement, in evidence order:
    1. a port carrying a MAC that belongs to a known device's interface links
       to that device on that interface (catches hypervisor multi-uplinks that
       don't speak LLDP). Several known devices on one port are one managed
       switch with the rest behind it, else an inferred unmanaged switch
       with all of them hung behind it — never one cable per device;
    2. otherwise, many MACs on a non-linked port => inferred unmanaged switch;
    3. otherwise, a uniquely-seen MAC is a wired endpoint on that port.
    A port cabled to a pass-through (passthroughs.far_ends) places what it
    learns at the far end, and nothing on it is inferred.
    A port declared to feed an unmanaged switch follows the same rules, but
    the switch is always there, under the declared name: whatever the port
    would link to or place on itself is behind that switch."""
    from .ports import port_kind

    linked = set()
    stated = set()   # pairs of devices
    # fdb-inference and fdb-uplink links are DERIVED from these same MACs —
    # counting them as "linked" would hide the MACs on the next run, so their
    # evidence could never refresh (and would wrongly age out)
    for r in conn.execute(
            "SELECT a_device, a_interface, b_device, b_interface FROM links "
            f"WHERE source NOT IN ({marks(INFERRED)})", INFERRED):
        linked.add((r["a_device"], r["a_interface"]))
        linked.add((r["b_device"], r["b_interface"]))
        stated.add(frozenset((r["a_device"], r["b_device"])))
    # LLDP links store the port by its ifAlias description (the user-visible
    # name); FDB entries use the SNMP ifName. Bridge the gap: if a description
    # is in linked, also mark the corresponding ifName as linked so FDB
    # inference doesn't fire on an inter-switch uplink just because the two
    # sources use different identifiers for the same physical port.
    for r in conn.execute(
            "SELECT d.name AS dev, i.name AS ifname, i.description AS desc "
            "FROM interfaces i JOIN devices d ON d.id = i.device_id "
            "WHERE i.description IS NOT NULL AND i.description != ''"):
        if (r["dev"], r["desc"]) in linked:
            linked.add((r["dev"], r["ifname"]))
    # interface MAC -> (owner device, interface name)
    if_by_mac: dict[str, tuple[str, str]] = {}
    self_macs: set[str] = set()
    for r in conn.execute(
            "SELECT d.name AS dev, i.name AS iface, i.mac FROM interfaces i "
            "JOIN devices d ON d.id = i.device_id WHERE i.mac IS NOT NULL"):
        m = canon_mac(r["mac"])
        if not m:
            continue
        # several interfaces can share one MAC (ESXi gives vmk0 its backing
        # pnic's address). Prefer the physical one: it's the actual cable end,
        # and without this the winner would depend on row order.
        prev = if_by_mac.get(m)
        if prev is None or (port_kind(prev[1]) != "physical"
                            and port_kind(r["iface"]) == "physical"):
            if_by_mac[m] = (r["dev"], r["iface"])
        self_macs.add(m)

    # switch ports that lead through a pass-through (#642). A port declared to
    # feed an unmanaged switch leads to that switch
    quiet = Quiet(conn)
    # A pass-through lasts EVIDENCE_TTL, also a hypervisor's: it is set up, and
    # doesn't come and go as a hint does
    through = passthroughs.far_ends(
        conn, lambda row: _past(row, EVIDENCE_TTL) and not quiet.keeps(row),
        lambda row: _outlived(row, quiet))
    for _, ddev, diface in declared or []:
        through.pop((ddev, diface), None)
    passthroughs.withdraw(conn, through)

    # An endpoint on a port that a real link claims is superseded too: the
    # port leads to a known device, so the MAC belongs to it rather than
    # floating free behind the port. Skipping linked ports below stops new
    # ones; this retracts any written before the link was known. A
    # pass-through's far end keeps its hosts whatever cable names it.
    if linked:
        conn.executemany(
            "DELETE FROM endpoints WHERE source = 'fdb' AND device = ? "
            "AND interface = ?", sorted(linked - set(through.values())))

    # A MAC belonging to a known device's interface IS that device, not an
    # anonymous endpoint sitting behind a port. New endpoints already respect
    # that (see `plain` below), but rows written before the owning collector
    # was configured had no way to know, and nothing ever retracted them —
    # so adding an integration to a working install left the hosts it
    # identifies duplicated as endpoints. Only 'fdb' rows are withdrawn:
    # address-book sources carry hostnames and IPs worth keeping.
    stale = [(r["id"],) for r in conn.execute(
        "SELECT id, mac FROM endpoints WHERE source = 'fdb'")
        if canon_mac(r["mac"]) in self_macs]
    if stale:
        conn.executemany("DELETE FROM endpoints WHERE id = ?", stale)

    # MAC-table entries on a down port or a mirror port place nothing
    down_ports = set(residue_ports(conn))

    # a host whose switch now learns it only on other ports has left its
    # placed port, even if no port below can take it in
    _withdraw_moved_placements(conn, down_ports)

    # what each device's own MAC table says, for telling a managed switch
    # from the hosts behind it (see _learned_behind); a mirror port's table
    # describes the whole fabric and says nothing about where a MAC lives
    monitor = _monitor_ports(conn)
    fdb_at: dict[tuple[str, str], set[str]] = {}
    for r in conn.execute("SELECT DISTINCT device, interface, mac FROM fdb"):
        if (r["device"], r["interface"]) not in monitor:
            fdb_at.setdefault((r["device"], canon_mac(r["mac"])),
                              set()).add(r["interface"])
    dev_macs: dict[str, set[str]] = {}
    for m, (d, _) in if_by_mac.items():
        dev_macs.setdefault(d, set()).add(m)
    clients_of: dict[str, set[str]] = {}
    for r in conn.execute("SELECT device, mac FROM endpoints "
                          "WHERE source != 'fdb' AND device IS NOT NULL"):
        clients_of.setdefault(r["device"], set()).add(canon_mac(r["mac"]))

    edge: dict[str, list[tuple[str, str]]] = {}   # mac -> [(device, port)]
    per_port: dict[tuple[str, str], set[str]] = {}
    behind: dict[str, set[tuple[str, str]]] = {}   # mac -> pass-through ports
    entries = MacEntries(conn)
    gone = _gone_devices(conn)

    def elsewhere(port: tuple[str, str], dev: str) -> bool:
        """Whether a MAC learned on the port isn't behind `dev`: the port has
        no known cable, and learns neither `dev` itself nor what hangs off
        it. Nothing is learned through a switch that is down."""
        return port not in linked and not any(
            port[1] in fdb_at.get((port[0], m), ()) for m in dev_macs.get(dev, ())) \
            and (dev in gone or not entries.leads_to(port, dev))

    # DISTINCT: two sources can each own a row for the same triple, but one
    # observation must not count twice (a doubled edge[] entry would break
    # the uniquely-seen endpoint placement below)
    for r in conn.execute("SELECT DISTINCT device, interface, mac FROM fdb"):
        port = (r["device"], r["interface"])
        if (port in linked and port not in through) or port in down_ports:
            continue
        # an entry that no read has found for a week, or that a later read
        # contradicts, says nothing about where the MAC is (#569)
        if entries.age(r["mac"], port) > ENDPOINT_TTL or entries.superseded(
                r["mac"], port, residue=down_ports, gone=gone, elsewhere=elsewhere):
            continue
        if port in through:   # cabled: no inference from what it learns
            behind.setdefault(r["mac"], set()).add(port)
            continue
        edge.setdefault(r["mac"], []).append((r["device"], r["interface"]))
        per_port.setdefault((r["device"], r["interface"]), set()).add(r["mac"])

    parent_of = {r["name"]: r["parent"] for r in
                 conn.execute("SELECT name, parent FROM devices").fetchall()}

    tables = {d for d, _ in fdb_at}   # devices with a MAC table of their own

    def facing(x: str, dev: str) -> str:
        """The port where x's own MAC table learned `dev`, '?' if not one."""
        ports = {p for m in dev_macs.get(dev, ()) for p in fdb_at.get((x, m), ())}
        return ports.pop() if len(ports) == 1 else "?"

    def live(macs: set[str], port: tuple[str, str]) -> int:
        """How many of a port's MACs its switch still reports."""
        return sum(entries.age(m, port) <= EVIDENCE_TTL for m in macs)

    arp_seen: dict[str, float] = {}
    for r in conn.execute("SELECT mac, MAX(last_seen) AS at FROM address_sightings "
                          "WHERE kind = 'arp' GROUP BY mac"):
        arp_seen[canon_mac(r["mac"])] = r["at"]
    aps = {r[0] for r in conn.execute("SELECT name FROM devices WHERE role = 'ap'")}
    on_wifi = db.wifi_off_aps(conn)     # a gateway's own (#686)

    def place(mac: str, port: tuple[str, str], device: str, interface: str) -> None:
        """Place a MAC that `port` learned. While the switch still reports
        it, that is a sighting now, and so it is while ARP lists the host,
        which names no port but says the host is up. Both have EVIDENCE_TTL
        to report it again. An older entry keeps the host where it was, with
        the time it was last seen. It never takes a wireless client off the
        access point its controller names."""
        age = entries.age(mac, port)
        arp = arp_seen.get(canon_mac(mac), 0.0)
        row = conn.execute("SELECT device, interface FROM endpoints WHERE mac = ?",
                           (mac.lower(),)).fetchone()
        at = (row["device"], row["interface"]) if row is not None else None
        # an uplink that nothing names looks like an unmanaged switch: it
        # doesn't take a host off a port of the switch it leads to
        if interface == "?" and port not in declared_names and at != port \
                and at in edge.get(mac, ()) and entries.leads_to(port, at[0]):
            device, interface = at
            age = entries.age(mac, at)
        if age <= EVIDENCE_TTL:
            db.upsert_endpoint(conn, mac=mac, source="fdb", device=device,
                               interface=interface)
            return
        if at is not None and at[0] and (at[0] in aps or on_wifi.get(mac.lower()) == at[0]):
            return
        db.upsert_endpoint(conn, mac=mac, source="fdb", device=device,
                           interface=interface)
        # set, not raised: a DHCP reservation refreshes the row whether or
        # not anything holds it
        if arp < db.now() - EVIDENCE_TTL:
            conn.execute("UPDATE endpoints SET last_seen = ? WHERE mac = ?",
                         (max(db.now() - age, arp), mac.lower()))

    started = db.now()
    inferred = 0
    declared_names: dict[tuple[str, str], str] = {}
    for label, ddev, diface in (declared or []):
        if label and holds_name(conn, label):
            label = None        # Settings says so beside the entry (#795)
        declared_names[(ddev, diface)] = label or f"unmanaged@{ddev}:{diface}"
    # Prune stale unmanaged nodes. upsert_link sorts ends, so '?' may be on
    # either side. Two cases:
    #   declared node  whose port is no longer declared (or under a new label)
    #     → no longer authoritative — but only when the declarations were
    #     actually readable this run (prune_declared), or one bad poll with
    #     unreadable settings would wipe every declared node
    #   inference node whose port is declared now → it takes the entry's name
    for r in conn.execute(
            "SELECT d.source AS dsrc, "
            "  CASE WHEN l.a_interface='?' THEN l.b_device ELSE l.a_device END AS dev, "
            "  CASE WHEN l.a_interface='?' THEN l.b_interface ELSE l.a_interface END AS iface, "
            "  CASE WHEN l.a_interface='?' THEN l.a_device ELSE l.b_device END AS node "
            "FROM links l "
            "JOIN devices d ON d.name = CASE WHEN l.a_interface='?' THEN l.a_device ELSE l.b_device END "
            "WHERE l.source='fdb-inference' AND (l.a_interface='?' OR l.b_interface='?') "
            "AND d.role='unmanaged-switch'").fetchall():
        new = declared_names.get((r["dev"], r["iface"]))
        if r["node"] != new and (prune_declared if r["dsrc"] == "declared"
                                 else r["dsrc"] == "inference" and new):
            # if another port uses the old name now, don't move its rows:
            # they can't be told apart
            _rename_unmanaged(conn, r["node"],
                              None if r["node"] in declared_names.values() else new)
    for (dev, iface), name in declared_names.items():
        macs = per_port.get((dev, iface), set())
        db.upsert_device(conn, name=name, source="declared",
                         role="unmanaged-switch", status="up",
                         model=f"declared · {live(macs, (dev, iface))} MACs live @ {dev} {iface}")
        db.upsert_link(conn, a_device=dev, a_interface=iface,
                       b_device=name, b_interface="?", source="fdb-inference")
        # even where the port alone wouldn't place them (a known device beside
        # them, or too few); first, so that a port that does place one wins
        for mac in macs:
            if canon_mac(mac) not in self_macs:
                place(mac, (dev, iface), name, "?")
        inferred += 1
    # before the other ports, so that one that places a MAC wins
    crossed: dict[str, tuple[tuple[str, str], tuple[str, str]]] = {}
    for mac, ports in behind.items():
        if len(ports) == 1 and canon_mac(mac) not in self_macs:
            port = next(iter(ports))
            row = conn.execute("SELECT device, interface FROM endpoints WHERE mac = ?",
                               (mac.lower(),)).fetchone()
            # an AP behind the far end: its wireless clients stay on it
            if row and row["device"] \
                    and (row["device"] in aps or on_wifi.get(mac.lower()) == row["device"]) \
                    and (row["device"], row["interface"]) != through[port]:
                continue
            place(mac, port, *through[port])
            crossed[mac.lower()] = (port, through[port])
    crossed.update(_move_off_guessed_switches(conn, through, self_macs))
    surplus: list[tuple[str, str, str]] = []   # (device, port, far device) uplinks
    # a managed switch's port to a declared one: what it learns there is on that
    # switch or beyond it, not on a second one
    far_side = {(x, facing(x, dev)) for dev, iface in declared_names
                for m in per_port.get((dev, iface), ())
                for x in [if_by_mac.get(canon_mac(m), (dev,))[0]] if x != dev and x in tables}
    for (dev, iface), macs in per_port.items():
        named = (dev, iface) in declared_names
        if (dev, iface) in far_side and not named:
            continue
        ghost = declared_names.get((dev, iface), f"unmanaged@{dev}:{iface}")
        owners = {if_by_mac[canon_mac(m)] for m in macs
                  if canon_mac(m) in if_by_mac and if_by_mac[canon_mac(m)][0] != dev}
        if owners:
            # the port leads to known equipment (e.g. an ESXi uplink that
            # doesn't advertise LLDP) — link it, don't invent a switch.
            # A match on a VM's virtual NIC means the port physically goes to
            # the VM's host: collapse to the hypervisor. A match on a kernel
            # port (vmk0…) means the same for the host itself — and since no
            # cable ends on a vSwitch-backed port, the far end is '?', which
            # also collapses several vmks on one uplink into ONE cable.
            resolved: set[tuple[str, str]] = set()
            # far device -> its MACs here, by its own interfaces or a guest's
            direct: dict[str, set[str]] = {}
            guests: dict[str, set[str]] = {}
            for m in macs:
                hit = if_by_mac.get(canon_mac(m))
                if hit is None or hit[0] == dev:
                    continue
                od, oif = hit
                parent = parent_of.get(od)
                end = (parent, "?") if parent else \
                    (od, oif if port_kind(oif) == "physical" else "?")
                if end[0] != dev:
                    resolved.add(end)
                    (guests if parent else direct).setdefault(
                        end[0], set()).add(canon_mac(m))
            # A guest's MAC only says where the VM ran when it was read, and
            # a vMotion between the switch's table and vCenter's leaves it on
            # the old host's port. A device's own MAC on the port outranks
            # that: a host seen there only through a guest is no second
            # device and gets no cable. With no own MAC at all, guest
            # evidence links each host it names, as before.
            if direct:
                resolved = {e for e in resolved if e[0] in direct}
            seen_by = direct or guests
            ends = set(resolved)
            # A port has one cable. Several known devices behind it are
            # either one managed switch and what hangs off it (it learned
            # the others on its own downlinks: link to it alone), or a dumb
            # switch with all of them behind it — writing a link per owner
            # drew N cables out of one port (#98).
            if len(direct) > 1:
                near = [x for x in direct
                        if all(_learned_behind(x, ys, dev_macs.get(dev, set()),
                                               fdb_at, clients_of)
                               for y, ys in direct.items() if y != x)]
                if len(near) == 1:
                    resolved = {e for e in resolved if e[0] == near[0]}
                    _retract_uplinks(conn, *((ghost, "?") if named else (dev, iface)),
                                     keep=near[0])
                else:
                    resolved = set()
            elif len(seen_by) == 1:
                # an inferred dumb switch whose other hosts went quiet (their
                # MACs aged out of the table) stays until its evidence does
                hung = _hung_behind(conn, ghost)
                if len(hung) > 1 and hung >= set(seen_by):
                    resolved = set()
            if named:
                # a device behind the switch has no cable to the port as well,
                # nor one to the switch if a stated link joins them, its own
                # port has an entry, or it's on a managed switch there
                surplus += [(dev, iface, x) for x in seen_by]
                surplus += [(ghost, "?", x) for x, xs in seen_by.items()
                            if frozenset((ghost, x)) in stated
                            or (x, facing(x, dev)) in declared_names
                            or any(facing(y, dev) != "?" and _learned_behind(
                                y, xs, dev_macs[dev], fdb_at, clients_of)
                                for y in direct if y != x)]
                # a managed switch can have one MAC for all its ports, so take
                # the port from its own table: a wrong one would take an
                # inferred switch there off the map
                ends, resolved = ({(x, facing(x, dev) if x in tables else p) for x, p in e}
                                  for e in (ends, resolved))
                for x in tables & seen_by.keys():   # from before it had the entry
                    conn.execute(
                        "DELETE FROM links WHERE source = 'fdb-uplink' AND "
                        "((a_device = ?1 AND b_device = ?2 AND b_interface != ?3) OR "
                        " (b_device = ?1 AND a_device = ?2 AND a_interface != ?3))",
                        (ghost, x, facing(x, dev)))
            if seen_by and not resolved:
                plain = [m for m in macs if canon_mac(m) not in self_macs]
                if not named:
                    db.upsert_device(conn, name=ghost, source="inference",
                                     role="unmanaged-switch", status="up",
                                     model=f"~{live(macs, (dev, iface))} MACs behind "
                                           f"{dev} {iface}")
                    db.upsert_link(conn, a_device=dev, a_interface=iface,
                                   b_device=ghost, b_interface="?", source="fdb-inference")
                    _retract_uplinks(conn, dev, iface, keep=None)
                    inferred += 1
                else:   # but keep what another switch's table says in this run
                    conn.execute(
                        "DELETE FROM links WHERE source = 'fdb-uplink' AND last_seen < ? "
                        "AND ((a_device = ? AND a_interface = ?) OR "
                        "     (b_device = ? AND b_interface = ?))",
                        (started, dev, iface, dev, iface))
                for owner_dev, owner_if in ends:
                    db.upsert_link(conn, a_device=ghost, a_interface="?",
                                   b_device=owner_dev, b_interface=owner_if,
                                   source="fdb-uplink")
                for mac in plain if not named else ():   # placed above
                    place(mac, (dev, iface), ghost, "?")
                continue
            for owner_dev, owner_if in resolved:
                db.upsert_link(conn, a_device=ghost if named else dev,
                               a_interface="?" if named else iface,
                               b_device=owner_dev, b_interface=owner_if,
                               source="fdb-uplink")
            continue
        plain = [m for m in macs if canon_mac(m) not in self_macs]
        if named:   # placed above
            continue
        if len(plain) >= UNMANAGED_MAC_THRESHOLD:
            db.upsert_device(conn, name=ghost, source="inference",
                             role="unmanaged-switch", status="up",
                             model=f"~{live(plain, (dev, iface))} MACs behind {dev} {iface}")
            db.upsert_link(conn, a_device=dev, a_interface=iface,
                           b_device=ghost, b_interface="?", source="fdb-inference")
            inferred += 1
            for mac in plain:
                place(mac, (dev, iface), ghost, "?")
        else:
            for mac in plain:
                if len(set(edge.get(mac, [])) - far_side) == 1:
                    place(mac, (dev, iface), dev, iface)
    # last, because a switch behind a declared one may have linked its own
    # uplink to the declared port just now
    conn.executemany(
        "DELETE FROM links WHERE source = 'fdb-uplink' AND "
        "((a_device = ?1 AND a_interface = ?2 AND b_device = ?3) OR "
        " (b_device = ?1 AND b_interface = ?2 AND a_device = ?3))", surplus)
    passthroughs.record(conn, crossed)
    return inferred


def _apply_vnic_vlans(conn: sqlite3.Connection) -> int:
    """Turn hypervisor port group VLANs into per-port membership.

    A guest OS reports its interfaces but never their VLAN tags — the vSwitch
    adds and strips those, so from inside the VM the frames arrive untagged.
    The hypervisor knows, and MAC addresses join the two views: vCenter's
    'Network adapter 1' and the firewall's 'vmx1' are one NIC.

    Config-derived membership always wins; this only fills silence.

    The rows made here carry one of source_kinds.port_group_sources(), and
    every pass replaces them all. A plugin's port group gets a source that is
    no collector's name, so its own `port_vlans` rows are never among them.
    """
    from .collectors.vsphere import VGT_TRUNK
    from .ports import port_kind

    made = source_kinds.port_group_sources()
    conn.execute(f"DELETE FROM port_vlans WHERE source IN ({marks(made)})", made)
    have = {(r["device"], r["interface"]) for r in conn.execute(
        "SELECT device, interface FROM port_vlans")}
    sharing: dict[str, list[tuple[str, str]]] = {}
    for r in conn.execute(
            "SELECT d.name AS dev, i.name AS iface, i.mac FROM interfaces i "
            "JOIN devices d ON d.id = i.device_id WHERE i.mac IS NOT NULL"):
        m = canon_mac(r["mac"])
        if m:
            sharing.setdefault(m, []).append((r["dev"], r["iface"]))
    # Several interfaces can share one MAC. ESXi gives vmk0 its backing
    # pnic's address, and a port group describes the vmk, never the pnic:
    # tagging vmnic0 would turn the host's uplink into an access port and
    # starve the hypervisor (and its guests) of every other VLAN. So a
    # physical port loses to a kernel port on the same device (the inverse
    # of the cable-end preference). Only a kernel port: a guest firewall's
    # VLAN sub-interfaces ('vlan01', 'vmx1.20') share their parent's MAC
    # too, and a trunk port group describes the parent. What's left is
    # ranked, not taken in row order: a guest's own NIC name ('vmx1')
    # first, then vCenter's label for the same NIC ('Network adapter 2'),
    # then sub-interfaces and the rest.
    rank = {"physical": 0, "kernel": 1}
    by_mac: dict[str, tuple[str, str]] = {}
    for m, cands in sharing.items():
        kern = {d for d, i in cands if port_kind(i) == "kernel"}
        cands = [(d, i) for d, i in cands
                 if port_kind(i) != "physical" or d not in kern]
        by_mac[m] = min(cands, key=lambda c: (rank.get(port_kind(c[1]), 2), c))
    known = {r["vid"] for r in conn.execute("SELECT vid FROM vlans")}
    n = 0
    for r in conn.execute("SELECT mac, vid, source FROM vnic_vlans"):
        target = by_mac.get(canon_mac(r["mac"]))
        if target is None or target in have:
            continue
        # VGT: the guest does its own tagging, so every VLAN the fabric knows
        # can pass — a trunk, exactly as a switch config would describe it
        vids = sorted(known) if r["vid"] == VGT_TRUNK else [r["vid"]]
        for vid in vids:
            conn.execute(
                "INSERT OR REPLACE INTO port_vlans (device, interface, vid, tagged, source) "
                "VALUES (?, ?, ?, ?, ?)",
                (*target, vid, int(r["vid"] == VGT_TRUNK),
                 source_kinds.port_group_source(r["source"])))
        n += 1
    return n


def no_vlan_ports(conn: sqlite3.Connection) -> dict[tuple[str, str], sqlite3.Row]:
    """The ports whose config says that they carry no VLAN (#285), by their
    port_roles row: `routed`, or `no-vlan` for a trunk that allows none. A
    port with neither a row here nor in port_vlans is unknown, and passes
    every VLAN."""
    return {(r["device"], r["interface"]): r for r in conn.execute(
        "SELECT * FROM port_roles r WHERE role IN ('routed', 'no-vlan') "
        "AND NOT EXISTS (SELECT 1 FROM port_vlans v WHERE v.device = r.device "
        "                AND v.interface = r.interface)")}


def _propagate_vlans(conn: sqlite3.Connection,
                     filters: dict[tuple[str, str], set[int]] | None = None) -> None:
    """Trunks flood by default: a VLAN reported anywhere in the fabric is
    assumed to reach every device connected to it, EXCEPT through ports the
    operator declared filtered (PATCHBAY_VLAN_FILTER). Written back with
    source='trunk' so the UI can distinguish reported from assumed."""
    # per-port membership parsed from configs restricts flooding the same way
    # operator filters do; explicit declarations win on conflict
    parsed: dict[tuple[str, str], set[int]] = {k: set() for k in no_vlan_ports(conn)}
    for r in conn.execute("SELECT device, interface, vid FROM port_vlans"):
        parsed.setdefault((r["device"], r["interface"]), set()).add(r["vid"])
    filters = {**parsed, **(filters or {})}
    conn.execute("DELETE FROM device_vlans WHERE source = 'trunk'")
    fabric = {r["name"] for r in conn.execute(
        "SELECT name FROM devices "
        "WHERE role IN ('switch','router','firewall','hypervisor','ap')")}
    carried: dict[str, set[int]] = {}
    for r in conn.execute("SELECT device, vid FROM device_vlans"):
        carried.setdefault(r["device"], set()).add(r["vid"])
    links = [tuple(r) for r in conn.execute(
        "SELECT a_device, a_interface, b_device, b_interface FROM links")
        if r["a_device"] in fabric and r["b_device"] in fabric]
    # VM containment counts as a trunk: a virtualized firewall/appliance sees
    # whatever VLANs reach its hypervisor's uplinks
    links += [(r["name"], "vm", r["parent"], "") for r in conn.execute(
        "SELECT name, parent FROM devices WHERE parent IS NOT NULL")
        if r["name"] in fabric and r["parent"] in fabric]
    changed = True
    while changed:
        changed = False
        for ad, ai, bd, bi in links:
            passable = carried.get(ad, set()) | carried.get(bd, set())
            for end in ((ad, ai), (bd, bi)):
                if end in filters:
                    passable &= filters[end]
            for dev in (ad, bd):
                new = passable - carried.get(dev, set())
                if new:
                    carried.setdefault(dev, set()).update(new)
                    changed = True
    for dev, vids in carried.items():
        for vid in vids:  # PK keeps reported rows; only genuinely new ones land
            conn.execute("INSERT OR IGNORE INTO device_vlans (device, vid, source) "
                         "VALUES (?, ?, 'trunk')", (dev, vid))


def _drop_flooded_neighbors(conn: sqlite3.Connection) -> None:
    """CDP multicast flooded through a non-consuming switch makes a port
    'hear' devices that are hops away — a switch trunk hears a far vmnic,
    and a vmnic hears another host's vmnic. If a port has a discovery link
    to a managed switch, additional discovery neighbors on that same port
    are flood artifacts, not cables. Applies to switch-side (lldp) and
    hypervisor-side (a hint) discovery alike."""
    observed = link_sources.read(conn).observed
    switches = {r["name"] for r in conn.execute(
        "SELECT name FROM devices WHERE role = 'switch'")}
    by_port: dict[tuple[str, str], list[sqlite3.Row]] = {}
    for r in conn.execute(
            f"SELECT * FROM links WHERE source IN ({marks(observed)})",
            observed).fetchall():
        by_port.setdefault((r["a_device"], r["a_interface"]), []).append(r)
        by_port.setdefault((r["b_device"], r["b_interface"]), []).append(r)
    for (dev, iface), group in by_port.items():
        if len(group) < 2 or iface == "?":
            continue

        def far(r: sqlite3.Row) -> str:
            return r["b_device"] if r["a_device"] == dev else r["a_device"]

        if any(far(r) in switches for r in group):
            for r in group:
                if far(r) not in switches:
                    conn.execute("DELETE FROM links WHERE id=?", (r["id"],))


# app_state key: the cables the last normalize found moved, as
# [nic device, nic port, old device, old port] (#291)
MOVED_STATE = "moved_cables"

Move = tuple[tuple[str, str], tuple[str, str]]   # (nic, old switch port)


def _stored_moves(conn: sqlite3.Connection) -> set[Move]:
    """The stored moves, under the names devices have now: an alias added
    since renamed the cables' rows, and must rename the moves with them."""
    try:
        rows = json.loads(db.get_state(conn, MOVED_STATE) or "[]")
        stored = {((r[0], r[1]), (r[2], r[3])) for r in rows}
    except (TypeError, ValueError, IndexError):
        return set()
    name = stored_name_resolver(conn)
    return {((name(n[0]), n[1]), (name(o[0]), o[1])) for n, o in stored}


def moved_cables(conn: sqlite3.Connection) -> set[known_cables.Ends]:
    """The cables the last normalize found moved (_find_moves), as
    known_cables.ends_of orders them. Link-down skips them: normalize
    already dropped their rows and records, and reading its result rather
    than working it out again keeps the map and the alert in agreement."""
    return {known_cables.ends_of(*nic, *old) for nic, old in _stored_moves(conn)}


def _find_moves(conn: sqlite3.Connection,
                before: set[Move]) -> dict[Move, tuple[str, str]]:
    """Stated LLDP or UniFi cables from a hypervisor NIC that a fresher
    ESXi hint shows have moved, as {(nic, old switch port): new port}
    (#291).

    A source can keep reporting a neighbor on a port that is down: LibreNMS
    until its next discovery, and the row then lives on for EVIDENCE_TTL.
    Meanwhile the hint that places the NIC on its new port would be dropped
    as the weaker report, and the old cable would raise link-down. So a
    cable has moved when the freshest hint for its hypervisor end (the NIC)
    places the NIC on another switch port, and:

    - the old switch port reports oper down, and neither the NIC nor its
      new port does. While the old port is up the reports disagree, and
      LLDP wins: a device without LLDP plugged into the vacated port
      brings the old cable back until the source forgets the neighbor;
    - the new port is one of its switch's ports, when patchbay knows that
      switch's ports: a hint that spells the old port another way is the
      same port flapping, not a move;
    - the hint is within its TTL and fresher than the cable: seen after the
      cable was last up (its known-cables record), or, with no record,
      after its link row was last reported. A report on a down port is the
      source's cache, not a sighting; the record's last_up is the cable's
      last real evidence, and a hint older than that never wins. A cable
      `before` holds (moved at the last normalize, its record since
      forgotten) needs no new proof;
    - no device at either cable or the hint is quiet: a powered-off host
      keeps its remembered cabling;
    - no declaration states the cable, and no stated cable claims the new
      port unless it is this NIC's (with its port, or as '?').

    A row whose NIC end is '?' (LLDP from a host whose port id is a MAC)
    is the cable that a record or `before` names for the same host and
    switch port."""
    links = link_sources.read(conn)
    hyper = {r["name"] for r in conn.execute(
        "SELECT name FROM devices WHERE LOWER(role) = 'hypervisor'")}
    hints: dict[tuple[str, str], tuple[tuple[str, str], float]] = {}
    for h in conn.execute(
            f"SELECT * FROM links WHERE source IN ({marks(links.hint)}) "
            "ORDER BY COALESCE(last_seen, 0) DESC, id DESC", links.hint):
        if _past_ttl(h, links):
            continue
        a, b = (h["a_device"], h["a_interface"]), (h["b_device"], h["b_interface"])
        if "?" in (a[1], b[1]) or (a[0] in hyper) == (b[0] in hyper):
            continue
        nic, port = (a, b) if a[0] in hyper else (b, a)
        # only the freshest hint for each NIC speaks, as in keep_hint_port
        hints.setdefault(nic, (port, h["last_seen"] or 0))
    if not hints:
        return {}
    records = {}
    for r in conn.execute("SELECT * FROM known_cables"):
        a, b = (r["a_device"], r["a_interface"]), (r["b_device"], r["b_interface"])
        records[(a, b)] = records[(b, a)] = (
            r["last_up"] if r["last_up"] is not None else r["first_seen"])
    # the NIC a record or the last normalize names for (host, switch port)
    named = {(old, nic[0]): nic for nic, old in (*records, *before)
             if nic[0] in hyper and nic[1] != "?"}
    reported: dict[Move, float] = {}
    declared: set[Move] = set()
    claims: dict[tuple[str, str], set[tuple[str, str]]] = {}   # port -> far ends
    for r in conn.execute(
            f"SELECT * FROM links WHERE source IN ({marks(links.stated)})", links.stated):
        a, b = (r["a_device"], r["a_interface"]), (r["b_device"], r["b_interface"])
        claims.setdefault(a, set()).add(b)
        claims.setdefault(b, set()).add(a)
        if (a[0] in hyper) == (b[0] in hyper):
            continue
        nic, old = (a, b) if a[0] in hyper else (b, a)
        if nic[1] == "?":
            nic = named.get((old, nic[0]), nic)
        if r["source"] == "declared":
            declared.add((nic, old))
        else:
            reported[(nic, old)] = max(reported.get((nic, old), 0), r["last_seen"] or 0)
    ports: dict[str, set[str]] = {}
    for r in conn.execute("SELECT d.name AS dev, i.name AS iface FROM interfaces i "
                          "JOIN devices d ON d.id = i.device_id"):
        ports.setdefault(r["dev"], set()).add(r["iface"])
    down = known_cables.down_ports(conn)
    quiet = _quiet_devices(conn)
    moved = {}
    candidates = set(reported) | before | {k for k in records if k[0][0] in hyper}
    for nic, old in candidates - declared:
        new, seen = hints.get(nic, (None, 0))
        since = records.get((nic, old), reported.get((nic, old), 0))
        if (new is None or new == old or old not in down or nic in down
                or new in down or {nic[0], old[0], new[0]} & quiet
                or (new[0] in ports and new[1] not in ports[new[0]])
                or claims.get(new, set()) - {nic, (nic[0], "?")}
                or (seen <= since and (nic, old) not in before)):
            continue
        moved[(nic, old)] = new
    return moved


def _drop_superseded_inference(conn: sqlite3.Connection) -> None:
    """A port has one cable: keep the strongest report of it. A discovery-
    protocol link supersedes a cable source's and a hypervisor hint for the
    same port, a cable source's supersedes the hint, and any stated link
    supersedes FDB inference."""
    links = link_sources.read(conn)

    def port_set(sources: tuple[str, ...]) -> set[tuple[str, str]]:
        s = set()
        for r in conn.execute(
                f"SELECT * FROM links WHERE source IN ({','.join('?' * len(sources))})",
                sources):
            # a '?' end is an unknown port, not a port identity — letting it
            # into the set would make one unknown-port link on a device
            # suppress every other unknown-port link on that device
            if r["a_interface"] != "?":
                s.add((r["a_device"], r["a_interface"]))
            if r["b_interface"] != "?":
                s.add((r["b_device"], r["b_interface"]))
        return s

    def drop_where(sources: tuple[str, ...], stronger: set[tuple[str, str]]) -> None:
        for r in conn.execute(f"SELECT * FROM links WHERE source IN ({marks(sources)})",
                              sources).fetchall():
            if (r["a_interface"] != "?" and
                    (r["a_device"], r["a_interface"]) in stronger) or \
               (r["b_interface"] != "?" and
                    (r["b_device"], r["b_interface"]) in stronger):
                conn.execute("DELETE FROM links WHERE id=?", (r["id"],))

    def keep_hint_port(stronger_sources: tuple[str, ...]) -> None:
        """A hypervisor hint names the pnic ("esx1:vmnic0 <-> sw1:1/0/1").
        A stronger row for the same switch port may not know it: LLDP
        from a host whose port id is a MAC arrives as "esx1:?". The hint
        is about to be dropped, so hand its pnic to that row's "?" end
        first; otherwise the cable loses its host-side port.

        Hints outlive LLDP rows (HINT_TTL), so an old hint can describe
        a cable that has since moved. A port has one cable, so only the
        freshest hint for each end speaks, and a pnic that a stronger row
        already places is never placed a second time."""
        stronger = port_set(stronger_sources)
        spoken: set[tuple[str, str]] = set()
        for h in conn.execute(
                f"SELECT * FROM links WHERE source IN ({marks(links.hint)}) "
                "ORDER BY COALESCE(last_seen, 0) DESC, id DESC", links.hint).fetchall():
            ends = [(h["a_device"], h["a_interface"]),
                    (h["b_device"], h["b_interface"])]
            if any(e[1] == "?" for e in ends):
                continue
            stale = any(e in spoken for e in ends)
            spoken.update(ends)
            if stale:   # a fresher hint already placed one of these ends
                continue
            for port, (host, pnic) in ((ends[0], ends[1]), (ends[1], ends[0])):
                if (host, pnic) in stronger:
                    continue
                row = conn.execute(
                    f"SELECT id, CASE WHEN a_device = ? AND a_interface = ? "
                    f"THEN 'b_interface' ELSE 'a_interface' END AS col "
                    f"FROM links WHERE source IN ({marks(stronger_sources)}) AND ("
                    f"(a_device = ? AND a_interface = ? AND b_device = ? "
                    f"AND b_interface = '?') OR "
                    f"(b_device = ? AND b_interface = ? AND a_device = ? "
                    f"AND a_interface = '?')) ORDER BY id LIMIT 1",
                    (*port, *stronger_sources, *port, host, *port, host)).fetchone()
                if row is not None:
                    _rewrite_link_field(conn, row["id"], row["col"], pnic)
                    stronger.add((host, pnic))

    # a cable that a fresher hint shows has moved is no longer the stronger
    # report: its rows go, so the hint below survives and draws the cable
    # with its NIC, and claims the new port from fdb-uplink inference (#291).
    # So does its known-cables record: the stored result stands in for the
    # record's last_up while the source still reports the old neighbor, and
    # nothing is left to raise link-down once the hint lapses. First, so
    # the old LLDP row can't drop a UniFi row of the new cable below
    moves = _find_moves(conn, _stored_moves(conn))
    for (nic, old), new in moves.items():
        for host_end in (nic, (nic[0], "?")):
            conn.execute(
                f"DELETE FROM links WHERE source IN ({marks(links.reported)}) AND ("
                "(a_device = ? AND a_interface = ? AND b_device = ? AND b_interface = ?) OR "
                "(a_device = ? AND a_interface = ? AND b_device = ? AND b_interface = ?))",
                (*links.reported, *host_end, *old, *old, *host_end))
        # a controller labels the switch port its own way ("Port 7"): its row
        # of the cable joins the NIC to the old switch under another name.
        # Not when the NIC moved to another port of the same switch, where
        # such a row can be the new cable
        if new[0] != old[0]:
            conn.execute(
                f"DELETE FROM links WHERE source IN ({marks(links.controller)}) AND ("
                "(a_device = ? AND a_interface = ? AND b_device = ?) OR "
                "(b_device = ? AND b_interface = ? AND a_device = ?))",
                (*links.controller, *nic, old[0], *nic, old[0]))
        for host_end in (nic, (nic[0], "?")):
            known_cables.forget(conn, known_cables.ends_of(*host_end, *old))
    db.set_state(conn, MOVED_STATE, json.dumps(sorted([*n, *o] for n, o in moves)))

    # a controller relays its own LLDP discovery: stronger than a
    # hypervisor's intermittent CDP hint, weaker than the device-level
    # protocol (when LibreNMS hears the same cable over LLDP, one cable wins)
    drop_where(links.controller, port_set(DEVICE))
    # a cable source knows its own ends, and the port at the other side only
    # at second hand: what the devices on that port discovered wins
    drop_where(links.cable, port_set(links.discovery))

    keep_hint_port(links.reported)
    drop_where(links.hint, port_set(links.reported))
    drop_where(("fdb-uplink",), port_set(links.over_uplink))

    # an INFERRED unmanaged switch can't share a port with a real link: once
    # lldp/hint/declared/uplink claims the port (e.g. a hypervisor came up and
    # its VM MACs, briefly ownerless, had spawned a ghost switch), retire the
    # inferred device and its link. Operator-declared unmanaged switches are
    # exempt — the settings are their authority.
    real = port_set(links.over_inferred_switch)
    for r in conn.execute(
            "SELECT * FROM links WHERE source = 'fdb-inference'").fetchall():
        a, b = (r["a_device"], r["a_interface"]), (r["b_device"], r["b_interface"])
        if a not in real and b not in real:
            continue
        # the far end (interface '?') is the inferred switch. Only retire ones
        # WE invented (source='inference'); an operator-declared unmanaged
        # switch is authoritative and keeps both its device and its link.
        ghost = r["b_device"] if r["b_interface"] == "?" else r["a_device"]
        row = conn.execute("SELECT source FROM devices WHERE name = ?",
                           (ghost,)).fetchone()
        if row and row["source"] == "inference":
            # with the hosts it hung behind itself (fdb-uplink from '?')
            conn.execute("DELETE FROM links WHERE a_device = ? OR b_device = ?",
                         (ghost, ghost))
            conn.execute("DELETE FROM devices WHERE name = ?", (ghost,))
            conn.execute("DELETE FROM endpoints WHERE device = ?", (ghost,))

    # Second pass, by device pair rather than by port, and last on purpose.
    # A controller stores the operator's port label ("SFP1 - core (uplink)")
    # where LibreNMS reads the SNMP ifName ("0/9"), so the port-set check
    # above can't tell that the two rows are one cable. When lldp reports at
    # least as many links between a pair as a controller does, its rows are
    # that cable seen twice and go (each controller counted on its own); two lldp plus two unifi is two real
    # cables seen by both, and stays two. This runs after the weaker-source
    # passes so the unifi row still claims its labeled port against
    # fdb-uplink inference and ghost switches before it is retired (#56).
    lldp_pairs = Counter(
        (r["a_device"], r["b_device"]) for r in conn.execute(
            f"SELECT a_device, b_device FROM links WHERE source IN ({marks(DEVICE)})",
            DEVICE))
    # a cable source words the port at the other side its own way too
    relays = links.controller + links.cable
    relayed: dict[tuple[str, str, str], list[int]] = {}
    for r in conn.execute(
            f"SELECT id, source, a_device, b_device FROM links WHERE source IN ({marks(relays)})",
            relays):
        relayed.setdefault((r["source"], r["a_device"], r["b_device"]), []).append(r["id"])
    for (_, *pair), ids in relayed.items():
        if lldp_pairs[tuple(pair)] >= len(ids):
            conn.executemany("DELETE FROM links WHERE id = ?", [(i,) for i in ids])


EVIDENCE_TTL = 2 * 3600  # ~24 missed 5-minute polls
# ...but a source is only allowed to expire evidence it actually re-reports,
# and a hypervisor's hint comes and goes.
# An ESXi CDP hint is valid for ~60s after each advertisement, so vSphere
# legitimately returns nothing for a live uplink on most polls; holding it to
# the same clock as LLDP made real links blink out and back every couple of
# hours. Absence of an intermittent report is not evidence of absence.
HINT_TTL = 24 * 3600


QUIET_STATUS = ("down", "notresponding", "disconnected", "disabled")

# Endpoints are observations (ARP, leases, controller clients, the IPAM
# address book), and every writer refreshes its rows each poll — so a row
# this old is a device that left, an address book entry deleted from IPAM,
# or a collector that was unconfigured. /drift must not treat it as a live
# sighting. Generous next to EVIDENCE_TTL because endpoints come and go by
# nature (a laptop's week off is not a topology change).
ENDPOINT_TTL = 7 * 86400


def _quiet_devices(conn: sqlite3.Connection) -> set[str]:
    return {r["name"] for r in conn.execute(
        f"SELECT name FROM devices WHERE LOWER(status) IN "
        f"({','.join('?' * len(QUIET_STATUS))})", QUIET_STATUS)}


class Quiet:
    """What the quiet-end exemption reads: the quiet devices, and every
    device's name, since the exemption holds only for a row that the maps
    can draw (#549)."""

    def __init__(self, conn: sqlite3.Connection):
        self.links = link_sources.read(conn)    # for each row's TTL
        self.quiet = _quiet_devices(conn)
        self.names = {r[0] for r in conn.execute("SELECT name FROM devices")}

    def keeps(self, row: sqlite3.Row) -> bool:
        """Whether a quiet end exempts the row: one end is a quiet device
        and the other is a device too. A row to a name that is no device,
        such as a switch removed from Settings, can't be drawn, so a quiet
        end keeps nothing alive for it."""
        ends = (row["a_device"], row["b_device"])
        return bool(self.quiet.intersection(ends)) and self.names.issuperset(ends)


def _past(row: sqlite3.Row, ttl: float) -> bool:
    return (row["last_seen"] or 0) < db.now() - ttl


def _past_ttl(row: sqlite3.Row, links: LinkSources) -> bool:
    """Whether a discovered link row has gone unreported for longer than
    its source's TTL."""
    return _past(row, HINT_TTL if row["source"] in links.hint else EVIDENCE_TTL)


def _outlived(row: sqlite3.Row, quiet: Quiet) -> bool:
    """Whether a discovered link row is past its source's TTL, and no end
    is a quiet device whose silence explains it: the row expires."""
    return _past_ttl(row, quiet.links) and not quiet.keeps(row)


def _expire_stale_evidence(conn: sqlite3.Connection) -> int:
    """Discovered evidence that stops being reported ages out: a moved cable's
    old lldp row, an inferred switch whose MACs vanished. Live rows are
    refreshed every poll (collector upserts and the inference pass), so
    anything older than the TTL is genuinely gone.

    Two exemptions. Declared rows never expire — the operator's declaration is
    their lifecycle. And evidence touching a device that is *down* is kept:
    silence from a powered-off box explains itself, so its cabling is
    remembered rather than forgotten. A homelab host that is normally off
    (a noisy backup server, say) must not lose its place on the map — and if
    a cable really did move meanwhile, the next poll after it powers on
    replaces the evidence anyway. The quiet exemption needs the row's other
    end to be a device as well: a row to a switch removed from Settings
    can't be drawn, and kept, it would outlive the switch for as long as the
    host stays off (#549)."""
    cutoff = db.now() - EVIDENCE_TTL
    quiet = Quiet(conn)
    feeds = unmanaged_feeds(conn)
    dropped = 0
    for r in conn.execute(
            "SELECT id, a_device, b_device, source, last_seen FROM links "
            "WHERE source != 'declared' AND COALESCE(last_seen, 0) < ?",
            (db.now() - min(EVIDENCE_TTL, HINT_TTL),)).fetchall():
        if not _outlived(r, quiet):
            continue
        conn.execute("DELETE FROM links WHERE id = ?", (r["id"],))
        dropped += 1
    # inferred unmanaged switches whose supporting evidence expired — unless
    # the switch that feeds them is itself quiet (no FDB, no MACs, no proof)
    for r in conn.execute(
            "SELECT name FROM devices WHERE source = 'inference' "
            "AND COALESCE(last_seen, 0) < ?", (cutoff,)).fetchall():
        feeder = feeds.get(r["name"], (None, None))[0]
        if feeder in quiet.quiet:
            continue
        conn.execute("DELETE FROM devices WHERE name = ?", (r["name"],))
        conn.execute("DELETE FROM links WHERE a_device = ? OR b_device = ?",
                     (r["name"], r["name"]))
        # the ghost's placed endpoints too — the other retirement paths do
        # this, and nothing re-places a MAC that's absent from fdb
        conn.execute("DELETE FROM endpoints WHERE device = ?", (r["name"],))
        dropped += 1
    return dropped


def _retire_removed_seeds(conn: sqlite3.Connection, seeds: dict[str, str],
                          prune: bool = True) -> None:
    """Drop the seed aliases whose entry is gone (#126). Nothing else
    deletes a seed alias, so removing an entry would otherwise keep
    rewriting whatever later turns up under the old name onto the old
    target. A merge that rewrites the alias makes it a merge row: the row
    is then the identity rule's, not the operator's. Retiring waits for a
    readable declaration set (`prune`), so a false empty can't drop every
    seed."""
    if not prune:
        return
    for r in conn.execute("SELECT alias FROM aliases WHERE kind = ?",
                          (db.ALIAS_SEED,)).fetchall():
        if r[0] not in seeds:
            conn.execute("DELETE FROM aliases WHERE alias = ?", (r[0],))


class Aliases:
    """The aliases as the maps, `find`, and the device page read a hostname:
    one rule for an alias entered with its domain or without (#257)."""

    def __init__(self, conn: sqlite3.Connection):
        self._stored: dict[str, str] = {}
        self._folded: dict[str, set[str]] = {}
        with_domain: dict[str, dict[str, str]] = {}    # short -> {as entered: target}
        for alias, canonical in conn.execute("SELECT alias, canonical FROM aliases"):
            self._stored[alias] = canonical
            full, short = self._fold(alias), canonical_name(alias)
            self._folded.setdefault(full, set()).add(canonical)
            if full != short:
                with_domain.setdefault(short, {})[full] = canonical
        # the short form of such an alias counts only while it can't be
        # another host: a device's name, or another alias's target
        own = {t.lower() for t in self._stored.values()}
        own.update(r[0].lower() for r in conn.execute("SELECT name FROM devices"))
        self._short = {short: next(iter(entries.values()))
                       for short, entries in with_domain.items()
                       if short not in own and len(set(entries.values())) == 1}
        if not self._short:
            return
        # or a host that sources or IPAM know only by its MAC: one in another
        # domain, or one with the short name while another MAC has the full one
        full_on: dict[str, set[str]] = {}
        short_on: dict[str, set[str]] = {}
        for name, mac in conn.execute(
                "SELECT hostname, mac FROM endpoints WHERE hostname IS NOT NULL UNION "
                "SELECT hostname, mac FROM address_sightings WHERE hostname IS NOT NULL UNION "
                "SELECT hostname, mac FROM ipam_addresses WHERE hostname IS NOT NULL"):
            written = self._fold(name)
            short = written.partition(".")[0]
            if short not in self._short or canonical_name(name) != short:
                continue
            if written != short and written not in with_domain[short]:
                del self._short[short]
            elif m := real_mac(mac):        # IPAM can have none, or a placeholder
                (short_on if written == short else full_on).setdefault(short, set()).add(m)
        for short, macs in full_on.items():
            if short_on.get(short, set()) - macs:
                self._short.pop(short, None)

    @staticmethod
    def _fold(name: str | None) -> str:
        return (name or "").strip().rstrip(".").lower()

    def as_written(self, name: str | None) -> str | None:
        """What an alias entered as `name` stands for, whatever the case.
        None when there is no such alias, or when several that differ only
        in case disagree."""
        targets = self._folded.get(self._fold(name), set())
        return self._stored.get((name or "").strip()) or (
            next(iter(targets)) if len(targets) == 1 else None)

    def target(self, name: str | None) -> str | None:
        """What `name` is an alias for, or None. The alias entered as `name`
        counts first, then the one for `name` without its domain. A name
        without a domain also matches an alias entered with one, unless the
        short name can be another host's. A name in another domain doesn't:
        "web.b.example.net" isn't "web.a.example.net"."""
        return self._target(name, canonical_name(name or ""))

    def _target(self, name: str | None, n: str) -> str | None:
        return (self.as_written(name) or self.as_written(n)
                or (self._short.get(n) if self._fold(name) == n else None))

    def host(self, name: str | None) -> str:
        """The host that a source's `name` belongs to: the alias's target, or
        else the canonical name."""
        n = canonical_name(name or "")
        return self._target(name, n) or n


def stored_name_resolver(conn: sqlite3.Connection) -> Callable[[str], str]:
    """A function from a collector's name for a device to the name normalize
    stores it under: through the aliases table, chains collapsed as
    _rename_refs does, then canonicalized. A device merged under another one
    (a declared alias, a serial, an identity merge with another source) is
    stored under a name that is not the collector's. The table is the last
    normalize run's, and one follows each collector's turn. So after an alias
    changes, this can already give the new name, with the rows that the last
    poll left still under the old one."""
    alias_map = dict(conn.execute("SELECT alias, canonical FROM aliases"))

    def resolve(name: str) -> str:
        seen: set[str] = set()
        for n in (name, canonical_name(name)):
            while n in alias_map and n not in seen:
                seen.add(n)
                n = alias_map[n]
            if seen:
                return canonical_name(n)
        return canonical_name(name)

    return resolve


def declared_name_resolver(conn: sqlite3.Connection, *,
                           stored_first: bool = False) -> Callable[[str], str]:
    """Resolve a device name an operator typed into a declaration the way
    discovered names resolve (#126): through the aliases table, then by
    canonical name ("core1.lab.example" and "Core1" are "core1"), then by
    the rule the maps read a name with (Aliases): they would otherwise take
    a cable's far end for a device that the cable doesn't end at (#257). A
    name that resolves to nothing known stays as written: a name-only far end
    ("basement-tv") is often a host no source reports. Call it after the
    merge and rename passes, once the aliases table is final. `stored_first`:
    a stored device's own name is that device, even if it's another name for a
    second stored one, since an alias doesn't merge two that sources report."""
    names = {r[0] for r in conn.execute("SELECT name FROM devices")}
    alias_map = dict(conn.execute("SELECT alias, canonical FROM aliases").fetchall())
    # read once, and only for a name that the rules before it don't know
    aliases = functools.cache(lambda: Aliases(conn))

    def follow(name: str) -> str:
        seen: set[str] = set()
        while name in alias_map and name not in seen:
            seen.add(name)
            name = alias_map[name]
        return name

    def resolve(name: str) -> str:
        for n in (name, canonical_name(name)):
            if n in alias_map and not (stored_first and n in names):
                return follow(n)
            if n in names:
                return n
        target = aliases().target(name)
        return follow(target) if target else name
    return resolve


def resolve_declarations(
        conn: sqlite3.Connection,
        unmanaged: list[tuple[str | None, str, str]] | None = None,
        links: list[tuple[str, str, str, str]] | None = None,
        vlan_filters: dict[tuple[str, str], set[int]] | None = None,
) -> tuple[list[tuple[str | None, str, str]], list[tuple[str, str, str, str]],
           dict[tuple[str, str], set[int]]]:
    """PATCHBAY_UNMANAGED, PATCHBAY_LINKS and PATCHBAY_VLAN_FILTER with
    their device names resolved (declared_name_resolver). An unmanaged
    switch's label is its own identity and stays as written. Two filter
    entries that resolve to one port ("sw1:p1" and "SW1.lan:p1") pass
    the VLANs of both, so neither spelling silently overrides the other."""
    resolve = declared_name_resolver(conn)
    filters: dict[tuple[str, str], set[int]] = {}
    for (d, i), v in (vlan_filters or {}).items():
        filters.setdefault((resolve(d), i), set()).update(v)
    return ([(label, resolve(d), i) for label, d, i in unmanaged or []],
            [(resolve(ad), ai, resolve(bd), bi) for ad, ai, bd, bi in links or []],
            filters)


def _joins(row: sqlite3.Row, ad: str, ai: str, bd: str, bi: str,
           port_matches: Callable[[str, str], bool]) -> bool:
    """Whether a links row joins ad:ai to bd:bi in either orientation, each
    of its ports compared to the stated one by port_matches(row, stated)."""
    ra, rai, rb, rbi = (row["a_device"], row["a_interface"],
                        row["b_device"], row["b_interface"])
    return (((ra, rb) == (ad, bd) and port_matches(rai, ai) and port_matches(rbi, bi))
            or ((ra, rb) == (bd, ad) and port_matches(rai, bi) and port_matches(rbi, ai)))


def _fill_unknown_port(conn: sqlite3.Connection,
                       decl: tuple[str, str, str, str],
                       quiet: Quiet) -> tuple[str, str, str, str]:
    """A name-only declaration ("edge1:e1/1/24=tv") with its '?' end
    replaced by the port discovery reported for that cable: from a live
    LLDP, controller, cable source or hint row, else from the cable's known-cables record.
    Without it, the declaration that stands in when discovery goes quiet
    (a pulled cable) would be a different cable to link-down, `tv:?`
    instead of `tv:eth0`, and an open alert would resolve and fire again
    under the new key (#126). Unchanged when nothing names one port."""
    ad, ai, bd, bi = decl
    if (ai == "?") == (bi == "?"):
        return decl
    if ai == "?":
        b, b_if, a, a_if = _fill_unknown_port(conn, (bd, bi, ad, ai), quiet)
        return a, a_if, b, b_if
    pa, pb = sorted([ad, bd])
    live_sources = quiet.links.reported + quiet.links.hint

    def far_port(a_device, a_interface, b_device, b_interface) -> str | None:
        if (a_device, a_interface, b_device) == (ad, ai, bd):
            return b_interface
        if (b_device, b_interface, a_device) == (ad, ai, bd):
            return a_interface
        return None

    live = {far_port(r["a_device"], r["a_interface"], r["b_device"], r["b_interface"])
            for r in conn.execute(
                "SELECT * FROM links WHERE a_device=? AND b_device=? "
                f"AND source IN ({marks(live_sources)})", (pa, pb, *live_sources))
            if not _outlived(r, quiet)} - {None, "?"}
    known = {far_port(*r) for r in conn.execute(
        "SELECT a_device, a_interface, b_device, b_interface FROM known_cables "
        "WHERE a_device=? AND b_device=?", (pa, pb))} - {None, "?"}
    # a remembered port that live discovery now ties to another near end
    # (tv moved to edge2, which reports tv:eth0) is that cable's, not this
    # one's: the declaration falls back to '?' rather than claim it twice
    for r in conn.execute(
            "SELECT * FROM links WHERE (a_device=? OR b_device=?) "
            f"AND source IN ({marks(live_sources)})", (bd, bd, *live_sources)):
        if _outlived(r, quiet):
            continue
        a, b = (r["a_device"], r["a_interface"]), (r["b_device"], r["b_interface"])
        for near, far in ((a, b), (b, a)):
            if far[0] == bd and near != (ad, ai):
                known.discard(far[1])
    ports = live or known
    return (ad, ai, bd, next(iter(ports))) if len(ports) == 1 else decl


def _apply_declared_links(conn: sqlite3.Connection,
                          declared: list[tuple[str, str, str, str]],
                          prune: bool = True,
                          authoritative: set[tuple[str, str, str, str]] | None = None,
                          ) -> list[dict]:
    """Operator-stated cabling wins: insert it, and drop weaker evidence rows
    ('?' ends) for the same device pair that it supersedes. An authoritative
    declaration also hides live rows that contradict it, returning warnings."""
    quiet = Quiet(conn)
    links = quiet.links
    authoritative = set(authoritative or ())
    filled = []
    auth_declared: set[tuple[str, str, str, str]] = set()
    for d in declared:
        f = _fill_unknown_port(conn, d, quiet)
        filled.append(f)
        if d in authoritative:
            auth_declared.add(f)
    declared = filled
    # undeclaring must actually undeclare: retire rows whose declaration
    # has been removed from the settings — but only when we're sure we have
    # the full declaration set (prune=False when the DB read failed, so a
    # false empty can't delete real cabling)
    if prune:
        keep = set()
        for ad, ai, bd, bi in declared:
            keep.add((ad, ai, bd, bi))
            keep.add((bd, bi, ad, ai))
        for r in conn.execute(
                "SELECT id, a_device, a_interface, b_device, b_interface "
                "FROM links WHERE source='declared'").fetchall():
            if (r["a_device"], r["a_interface"],
                    r["b_device"], r["b_interface"]) not in keep:
                conn.execute("DELETE FROM links WHERE id=?", (r["id"],))
                # ...and its link-down memory (#79): undeclaring is how a
                # declared cable is retired, unless discovery still states it
                ends = known_cables.ends_of(r["a_device"], r["a_interface"],
                                            r["b_device"], r["b_interface"])
                if not conn.execute(
                        f"SELECT 1 FROM links WHERE source IN ({marks(links.reported)}) AND "
                        "((a_device=? AND a_interface=? AND b_device=? AND b_interface=?) "
                        "OR (a_device=? AND a_interface=? AND b_device=? AND b_interface=?))",
                        (*links.reported, *ends[0], *ends[1], *ends[1], *ends[0])).fetchone():
                    known_cables.forget(conn, ends)
    conflicts: list[dict] = []
    for ad, ai, bd, bi in declared:
        db.upsert_link(conn, a_device=ad, a_interface=ai,
                       b_device=bd, b_interface=bi, source="declared")
        # a cable source's row on either port goes, whatever it says is at the
        # other end: the operator's word wins over it. Even when a live row
        # below stands in for the declaration, or the port would then draw
        # the cable that the operator contradicts
        for port in ((ad, ai), (bd, bi)):
            if port[1] != "?":
                conn.execute(
                    f"DELETE FROM links WHERE source IN ({marks(links.cable)}) AND "
                    "((a_device=? AND a_interface=?) OR (b_device=? AND b_interface=?))",
                    (*links.cable, *port, *port))
        if (ad, ai, bd, bi) in auth_declared:
            for r in conn.execute(
                    f"SELECT * FROM links WHERE source IN ({marks(links.observed)})",
                    links.observed).fetchall():
                if _past_ttl(r, links):
                    continue
                a = (r["a_device"], r["a_interface"])
                b = (r["b_device"], r["b_interface"])
                if not (a[0] in quiet.names or b[0] in quiet.names):
                    continue
                if _joins(r, ad, ai, bd, bi, lambda x, y: y == "?" or x == y):
                    continue
                for near, far in (((ad, ai), (bd, bi)), ((bd, bi), (ad, ai))):
                    if near not in (a, b):
                        continue
                    other = b if a == near else a
                    if other == far:
                        continue
                    text = (
                        f"{near[0]}:{near[1]} is declared authoritatively to "
                        f"{far[0]}:{far[1]}, but is reported connected to "
                        f"{other[0]}:{other[1]} — the declared cable wins and "
                        "the report is hidden")
                    conflicts.append({"text": text, "near": list(near),
                                      "far": list(far), "seen": list(other)})
                    known_cables.forget(conn, known_cables.ends_of(
                        r["a_device"], r["a_interface"],
                        r["b_device"], r["b_interface"]))
                    conn.execute("DELETE FROM links WHERE id = ?", (r["id"],))
                    break
        pa, pb = sorted([ad, bd])
        # '?'-ended evidence of this cable is superseded, by the rule
        # _fuse_links fuses halves with; a second cable between the same
        # pair, on another port, is not this one and stays (#126)
        for r in conn.execute(
                "SELECT * FROM links WHERE a_device=? AND b_device=? "
                "AND source != 'declared' AND (a_interface='?' OR b_interface='?')",
                (pa, pb)).fetchall():
            if _joins(r, ad, ai, bd, bi,
                      lambda x, y: x == "?" or y == "?" or x == y):
                conn.execute("DELETE FROM links WHERE id=?", (r["id"],))
        # a declaration and a live report of the SAME cable are one cable, not
        # two parallel edges. Live discovery wins the draw — it confirms the
        # declaration and says more (the map upgrades from "operator says" to
        # "confirmed" when the host is up). The declaration is re-applied every
        # normalize, so it reappears the moment discovery goes quiet again.
        # A declared '?' end matches any port on its device: a name-only
        # declaration ("edge1:e1/1/24=tv") is the cable LLDP reports from
        # that port to tv, whatever tv calls its end (#126). A row past its
        # TTL confirms nothing: it expires this pass, and the declaration
        # must still be standing when it does, or link-down loses the cable.
        live = conn.execute(
            "SELECT * FROM links WHERE a_device=? AND b_device=? "
            f"AND source IN ({marks(links.observed)})", (pa, pb, *links.observed)).fetchall()
        if any(_joins(r, ad, ai, bd, bi, lambda x, y: y == "?" or x == y)
               and not _outlived(r, quiet) for r in live):
            a, b = sorted([(ad, ai), (bd, bi)])
            conn.execute(
                "DELETE FROM links WHERE a_device=? AND a_interface=? AND b_device=? "
                "AND b_interface=? AND source='declared'", (*a, *b))
    return conflicts


def _check_declarations(conn: sqlite3.Connection,
                        declared: list[tuple[str, str, str, str]],
                        authoritative: set[tuple[str, str, str, str]] | None = None,
                        ) -> list[str]:
    """Declarations are documentation, and documentation goes stale. Two ways
    to catch it, both reported on /settings:

    1. A port a declaration claims is reported by live discovery as going
       somewhere else. A port has one cable, so the observation wins and the
       declaration is dropped — silently keeping both would draw two cables
       out of one port with no clue which is real. Only a current
       observation decides (#549): within its source's TTL, with a device at
       one end at least. A row to a device that stopped existing went with
       it (forget_links), so a name that is no device here is a neighbor
       nothing monitors, which a live switch still reports. A row past
       the TTL that a quiet end keeps
       says where the cable was when the host went quiet, not where it is
       now. Declarations don't record when they were saved, so such a row
       never overrides one, even if it was last seen after the save. The
       declaration supersedes it instead: the row goes, so the port draws
       one cable. If the declaration is wrong, the old switch reports the
       cable again once the host is back, and the observation wins then.
    2. The switch's own port description names a different device. Nothing is
       dropped for this one (a description can be the stale half), but the
       disagreement is worth an operator's attention."""
    import re

    notes: list[str] = []
    authoritative = set(authoritative or ())
    quiet = Quiet(conn)
    links = quiet.links
    known = quiet.names
    observed: dict[tuple[str, str], tuple[str, str]] = {}
    # rows that only the quiet-end exemption keeps: port -> (row id, far device)
    remembered: dict[tuple[str, str], list[tuple[int, str]]] = {}
    for r in conn.execute(
            f"SELECT * FROM links WHERE source IN ({marks(links.observed)})", links.observed):
        a, b = (r["a_device"], r["a_interface"]), (r["b_device"], r["b_interface"])
        if not _past_ttl(r, links):
            if a[0] in known or b[0] in known:
                observed[a], observed[b] = b, a
        elif quiet.keeps(r):
            remembered.setdefault(a, []).append((r["id"], b[0]))
            remembered.setdefault(b, []).append((r["id"], a[0]))
    descr: dict[tuple[str, str], str] = {
        (r["dev"], r["iface"]): r["descr"] for r in conn.execute(
            "SELECT d.name AS dev, i.name AS iface, i.description AS descr "
            "FROM interfaces i JOIN devices d ON d.id = i.device_id "
            "WHERE i.description IS NOT NULL AND i.description != ''")}

    for ad, ai, bd, bi in declared:
        auth = (ad, ai, bd, bi) in authoritative
        superseded: set[int] = set()
        for near, far in (((ad, ai), (bd, bi)), ((bd, bi), (ad, ai))):
            seen = observed.get(near)
            if seen and seen[0] != far[0]:
                if auth:
                    notes.append(
                        f"{near[0]}:{near[1]} is declared authoritatively to "
                        f"{far[0]}, but is reported connected to "
                        f"{seen[0]}:{seen[1]} — the declared cable wins")
                    for r in conn.execute(
                            f"SELECT * FROM links WHERE source IN ({marks(links.observed)})",
                            links.observed).fetchall():
                        a = (r["a_device"], r["a_interface"])
                        b = (r["b_device"], r["b_interface"])
                        if near in (a, b):
                            known_cables.forget(conn, known_cables.ends_of(
                                r["a_device"], r["a_interface"],
                                r["b_device"], r["b_interface"]))
                            conn.execute("DELETE FROM links WHERE id = ?", (r["id"],))
                    continue
                notes.append(
                    f"{near[0]}:{near[1]} is declared to {far[0]}, but is "
                    f"reported connected to {seen[0]}:{seen[1]} — the "
                    f"observation wins; change or delete the cable on Settings")
                conn.execute(
                    "DELETE FROM links WHERE source = 'declared' AND "
                    "((a_device=? AND a_interface=?) OR (b_device=? AND b_interface=?))",
                    (*near, *near))
                superseded.clear()
                break
            # a declaration to no device (a typo) supersedes nothing
            if far[0] in known:
                superseded.update(i for i, other in remembered.get(near, ())
                                  if other != far[0])
            text = descr.get(near)
            if text and far[0] not in known:
                continue
            if text and not re.search(rf"\b{re.escape(far[0])}\b", text, re.I):
                named = [n for n in known
                         if n != near[0] and re.search(rf"\b{re.escape(n)}\b", text, re.I)]
                if named:
                    notes.append(
                        f"{near[0]}:{near[1]} is declared to {far[0]}, but its "
                        f"port description says {named[0]} ({text!r}) — one of "
                        f"the two is out of date")
        conn.executemany("DELETE FROM links WHERE id = ?", [(i,) for i in superseded])
    return notes


def normalize(conn: sqlite3.Connection, seed_aliases: dict[str, str] | None = None,
              declared_unmanaged: list[tuple[str | None, str, str]] | None = None,
              declared_links: list[tuple[str, str, str, str]] | None = None,
              vlan_filters: dict[tuple[str, str], set[int]] | None = None,
              prune_declared: bool = True, *,
              authoritative_aliases: Iterable[str] | None = None,
              authoritative_links: Iterable[tuple[str, str, str, str]] | None = None,
              pass_through: Iterable[str] | None = None,
              ) -> str:
    # an identity alias would delete its own device's data; config.py warns
    # and drops these, this guards other callers
    seed_aliases = {a: c for a, c in (seed_aliases or {}).items() if a != c}
    auth_aliases = set(authoritative_aliases or ())
    for alias, canonical in seed_aliases.items():
        _set_alias(conn, alias, canonical, db.ALIAS_SEED)
    _retire_removed_seeds(conn, seed_aliases or {}, prune=prune_declared)
    before = conn.execute("SELECT COUNT(*) FROM devices").fetchone()[0]
    db.uncover_roles(conn)
    keys = {r["name"]: _identity_key(r)
            for r in conn.execute("SELECT * FROM devices").fetchall()}
    _retire_stale_aliases(conn, keys, set(seed_aliases))
    _retire_merge_survivors(conn, auth_aliases)
    groups: dict[str, list[sqlite3.Row]] = {}
    for r in conn.execute("SELECT * FROM devices").fetchall():
        groups.setdefault(_identity_key(r), []).append(r)
    kinds = source_kinds.read(conn)
    for key, rows in groups.items():
        _merge_group(conn, rows, key, kinds)
    _merge_authoritative_aliases(conn, auth_aliases, seed_aliases, kinds)
    _rename_refs(conn)
    chosen_roles.apply(conn)        # before anything below reads a role
    # a source can report a device under the name of a switch that someone
    # added, and write to the switch's row (#795). What only the switch had
    # goes: its model, and its cables. It goes before the next steps, which would give
    # such a cable the port of a device that has only one
    conn.execute("UPDATE devices SET model = NULL WHERE model LIKE 'declared · %' "
                 "AND role IS NOT 'unmanaged-switch'")
    conn.execute("DELETE FROM links WHERE source = 'fdb-inference' AND NOT EXISTS ("
                 "SELECT 1 FROM devices d WHERE d.role = 'unmanaged-switch' "
                 "AND d.name IN (links.a_device, links.b_device))")
    _demote_kernel_link_ends(conn)
    _fuse_links(conn)
    _fill_single_port_links(conn)
    # declarations name devices the way the operator typed them; resolve
    # them like discovered names, now that the aliases table is final
    declared_unmanaged, declared_links, vlan_filters = resolve_declarations(
        conn, declared_unmanaged, declared_links, vlan_filters)
    auth_links = set(resolve_declarations(
        conn, links=list(authoritative_links or ()))[1])
    pass_through_names = {declared_name_resolver(conn)(name)
                          for name in (pass_through or ())}
    # before anything reads the cables: a declaration check or link-down must
    # not see one to a neighbor that is behind another (#678)
    passed_on.apply(conn, EVIDENCE_TTL, declared_links or ())
    # Declarations are applied FIRST, because everything downstream reasons
    # about which ports are already claimed. Run afterwards, they arrived too
    # late for the first poll of a fresh database: an fdb-uplink duplicating a
    # declared cable survived (two edges from one port), and MACs learned on a
    # declared port became anonymous endpoints instead of belonging to the
    # device at the far end. Both stuck, because later polls found the
    # declarations already on disk and looked correct — so only a clean
    # install ever showed them.
    auth_conflicts = _apply_declared_links(conn, declared_links or [],
                                           prune=prune_declared, authoritative=auth_links)
    authoritative.rehome(conn, auth_links, pass_through_names)
    # after the merges, which bring a device's LibreNMS ports together
    # under the one row its other names folded into, and after the
    # declarations, whose cables keep their ends
    dropped = _drop_unreported_librenms_ports(conn)
    inferred = _place_endpoints_and_infer(conn, declared_unmanaged,
                                          prune_declared=prune_declared)
    _drop_flooded_neighbors(conn)
    _drop_superseded_inference(conn)
    conflicts = [c["text"] for c in auth_conflicts] + _check_declarations(
        conn, declared_links or [], auth_links)
    db.set_state(conn, "declaration_conflicts", json.dumps(conflicts))
    db.set_state(conn, "authoritative_conflicts", json.dumps(auth_conflicts))
    expired = _expire_stale_evidence(conn)
    # after expiry, so "stated now" means what the map draws now; the record
    # outlives an expired row, which is the point (#79)
    known_cables.record(conn, db.now())
    tagged = _apply_vnic_vlans(conn)
    _propagate_vlans(conn, vlan_filters)
    # housekeeping: raw payloads are a debugging window, not an archive
    db.prune_raw_payloads(conn)
    # ...and rate samples keep a week (the load view's peak reads a day).
    # This is the cycle's housekeeping, not one source's: the prune lived
    # in the librenms collector until UniFi became a second rate writer
    # (#53), and a site fed by UniFi alone would have kept every sample.
    conn.execute("DELETE FROM rate_history WHERE ts < ?",
                 (db.now() - 7 * 86400,))
    # ...boot times of devices no source has reported for a month go (#468)
    conn.execute("DELETE FROM device_boot WHERE seen_at < ?",
                 (db.now() - 30 * 86400,))
    # ...and alert history keeps a quarter, capped by count (ADR-0003)
    alerting.prune_history(conn)
    # ...and stale endpoint observations age out (see ENDPOINT_TTL): live
    # ones are re-upserted every poll by whichever source still sees them
    conn.execute("DELETE FROM endpoints WHERE COALESCE(last_seen, 0) < ?",
                 (db.now() - ENDPOINT_TTL,))
    # ...and so do address sightings (#198), on the same clock: each source
    # refreshes the ones it still sees and drops a MAC's old addresses
    conn.execute("DELETE FROM address_sightings WHERE last_seen < ?",
                 (db.now() - ENDPOINT_TTL,))
    # ...and the further addresses that the pages list (#579)
    conn.execute("DELETE FROM nic_addresses WHERE last_seen < ?",
                 (db.now() - ENDPOINT_TTL,))
    # Interfaces are keyed by device *id*, so retiring a device (a deleted VM,
    # a merged duplicate) leaves its ports behind with nothing to join to.
    # They are invisible on every page and harmless until something counts
    # rows, but they never leave on their own. Name-keyed tables (fdb,
    # port_vlans, endpoints) don't need this: their writers refresh them.
    conn.execute("DELETE FROM interfaces "
                 "WHERE device_id NOT IN (SELECT id FROM devices)")
    after = conn.execute("SELECT COUNT(*) FROM devices").fetchone()[0]
    n_links = conn.execute("SELECT COUNT(*) FROM links").fetchone()[0]
    return (f"{before} -> {counted(after, 'device')}, {counted(n_links, 'link')}, "
            f"{inferred} unmanaged inferred"
            + (f", {counted(tagged, 'vnic')} tagged from port groups" if tagged else "")
            + (f", {expired} stale evidence expired" if expired else "")
            + (f", {counted(dropped, 'unlisted port')} dropped" if dropped else ""))
