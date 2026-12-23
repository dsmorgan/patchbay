"""vSphere collector (pyVmomi against vCenter).

Pulls ESXi hosts, VMs (with their host placement), and each host's physical
NIC LLDP/CDP network hints — the data that ties hypervisor uplinks to
physical switch ports (link source 'vsphere-hint').

Also records each virtual NIC's port group VLAN. A VM's own OS can't see that
tag — the vSwitch adds and strips it — so the hypervisor is the only source
that knows which VLAN a guest interface sits on.
"""

from __future__ import annotations

import contextlib
import sqlite3
import ssl
from datetime import datetime, timezone
from typing import Any

from ..config import Settings
from .. import db, dns_fallback, limits, source_kinds
from ..sources import SOURCES
from ..words import counted
from . import register

NAME = "vsphere"
ANSWER_MAX = 20_000_000     # bytes: pyVmomi uses many times what it reads

# ESXi VLAN ID conventions on a port group
VGT_TRUNK = 4095   # the guest tags its own frames; every VLAN passes
NO_VLAN = 0        # the vSwitch doesn't tag — the physical port decides


def _dvpg_vlan(pg: Any) -> int | None:
    """VLAN of a distributed port group, or None when it isn't a plain
    single-VLAN group. A full 0-4094 trunk is VGT by another name."""
    spec = getattr(getattr(pg, "config", None), "defaultPortConfig", None)
    vlan = getattr(spec, "vlan", None)
    vid = getattr(vlan, "vlanId", None)
    if isinstance(vid, int):
        return vid
    if isinstance(vid, list):  # trunk range(s)
        return VGT_TRUNK if vid else None
    return None


def _epoch(when: Any) -> float | None:
    """A vCenter datetime (a host's bootTime) as epoch seconds; one with no
    time zone is UTC, as vCenter sends them. None for anything else."""
    if not isinstance(when, datetime):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.timestamp()


def _guest_nics(guest: Any) -> list[tuple[str, int | None, list[str]]]:
    """Each NIC that a VM's guest tools report (`guest.net`), as (MAC, the
    virtual device's key, every address), for the address lists (#579).
    `ipConfig.ipAddress` carries each address with its prefix and state;
    `ipAddress` is the flat list that older tools fill alone. An address
    that the guest calls invalid or a duplicate is left out. Empty when
    the tools don't run or report no NIC."""
    out = []
    for nic in (getattr(guest, "net", None) or []) if guest else []:
        mac = getattr(nic, "macAddress", None)
        if not mac:
            continue
        ips = [str(a) for a in (getattr(nic, "ipAddress", None) or [])]
        cfg = getattr(getattr(nic, "ipConfig", None), "ipAddress", None) or []
        for a in cfg:
            if str(getattr(a, "state", "") or "").lower() in ("invalid", "duplicate"):
                ips = [i for i in ips if i != getattr(a, "ipAddress", None)]
                continue
            if getattr(a, "ipAddress", None):
                ips.append(str(a.ipAddress))
        key = getattr(nic, "deviceConfigId", None)
        out.append((str(mac), key if isinstance(key, int) else None,
                    list(dict.fromkeys(ips))))
    return out


def _stored_row(conn: sqlite3.Connection, name: str) -> sqlite3.Row | None:
    """The device row a vCenter name already has, whoever owns it.
    normalize stores each device under its canonical name ("esx1" for
    vCenter's "esx1.example.net", "fw1" for "FW1"), so a lookup by
    vCenter's spelling alone misses the row. The lookup uses
    canonical_name only, the rule normalize merges by, so it never finds
    a device normalize keeps apart (an IP-named host, or "ubuntu-22.04"
    for "ubuntu-22.10"). It doesn't follow the alias table: this runs
    before normalize, so the table can still hold aliases a retired rule
    wrote ("192.0.2.21" -> "192"), and every alias a merge writes points
    at the alias's canonical name anyway."""
    from ..normalize import canonical_name

    for n in dict.fromkeys((name, canonical_name(name))):
        found = conn.execute("SELECT name, role, source FROM devices WHERE name = ?",
                             (n,)).fetchone()
        if found is not None:
            return found
    return None


def tls_context(verify: bool | str | ssl.SSLContext) -> ssl.SSLContext:
    if isinstance(verify, ssl.SSLContext):
        return verify
    if verify is True:
        return ssl.create_default_context()
    if verify is False:
        return ssl._create_unverified_context()
    return ssl.create_default_context(cafile=verify)


class VsphereCollector:
    name = NAME
    kind = source_kinds.HYPERVISOR
    title = SOURCES[NAME].title
    # its links' source, from before kinds existed. No part of the contract: a
    # plugin's links carry its name
    link_source = "vsphere-hint"

    def configured(self, settings: Settings) -> bool:
        return bool(settings.vsphere_host and settings.vsphere_user and settings.vsphere_pass)

    def _fetch(self, settings: Settings) -> dict[str, Any]:
        """Read the whole inventory from vCenter before anything is written.
        Every managed-object property access is a round trip to vCenter, and
        the caller's transaction holds SQLite's write lock from the first
        write on: walking the inventory between writes kept the UI locked
        out for the whole collection (#109). Data objects (a host's config,
        a VM's config) arrive whole, so reading them later is local."""
        from pyVim.connect import SmartStubAdapter
        from pyVmomi import vim

        ctx = limits.bound_tls(tls_context(settings.verify_for(NAME)), ANSWER_MAX,
                               limits.Clock(limits.ANSWER_S, limits.POLL_S,
                                            limits.POLL_TOTAL))

        # for connecting, where `ctx` has no say yet: pyVmomi looks up the API
        # version with no timeout, and a wedged vCenter would hang the poll
        import socket
        prev_timeout = socket.getdefaulttimeout()
        socket.setdefaulttimeout(30)
        try:
            # inside the try: a failed connect must restore the timeout too,
            # or the process (the web server, for /ops/poll) keeps it
            # what SmartConnect does, which can't be told not to ask for compression
            stub = SmartStubAdapter(host=settings.vsphere_host, sslContext=ctx,
                                    acceptCompressedResponses=False)
            content = vim.ServiceInstance("ServiceInstance", stub).RetrieveContent()
            content.sessionManager.Login(settings.vsphere_user, settings.vsphere_pass, None)
        except BaseException:
            socket.setdefaulttimeout(prev_timeout)
            raise
        try:
            dvpg_vlan: dict[str, int] = {}
            dv_view = content.viewManager.CreateContainerView(
                content.rootFolder, [vim.dvs.DistributedVirtualPortgroup], True)
            for pg in dv_view.view:
                vid = _dvpg_vlan(pg)
                if vid is not None:
                    dvpg_vlan[pg.key] = vid

            hosts = []
            host_view = content.viewManager.CreateContainerView(
                content.rootFolder, [vim.HostSystem], True)
            for host in host_view.view:
                host_runtime = host.runtime
                state = host_runtime.connectionState
                hosts.append({
                    "name": host.name, "state": state,
                    # the same data object as the state: no further call (#468)
                    "boot_time": getattr(host_runtime, "bootTime", None),
                    "moid": getattr(host, "_moId", None),
                    "config": host.config, "hardware": host.hardware,
                    # network hints need a live host to answer
                    "hints": (list(host.configManager.networkSystem.QueryNetworkHint())
                              if state == "connected" else []),
                })

            vms = []
            vm_view = content.viewManager.CreateContainerView(
                content.rootFolder, [vim.VirtualMachine], True)
            for vm in vm_view.view:
                config = vm.config
                if config and config.template:
                    continue
                runtime = vm.runtime
                guest = vm.guest
                vms.append({
                    "name": vm.name, "config": config,
                    "host": runtime.host.name if runtime.host else None,
                    "power": runtime.powerState,
                    "ip": guest.ipAddress if guest else None,
                    # part of the guest object read above: no further call
                    "net": _guest_nics(guest),
                })
        finally:
            with contextlib.suppress(Exception):    # vCenter ends an idle session itself
                content.sessionManager.Logout()
            stub.DropConnections()
            socket.setdefaulttimeout(prev_timeout)
        return {"dvpg_vlan": dvpg_vlan, "hosts": hosts, "vms": vms,
                "ethernet_card": vim.vm.device.VirtualEthernetCard}

    def collect(self, settings: Settings, conn: sqlite3.Connection) -> str:
        from ..normalize import canonical_name, forget_links, stored_name_resolver

        # the DNS fallback, for pyVmomi's connections to vCenter (#307)
        with dns_fallback.connecting(dns_fallback.scope_for(settings, NAME)):
            inv = self._fetch(settings)
        # the write phase: vCenter is disconnected, nothing below is network
        n_hosts = n_vms = n_hints = n_tags = 0
        # port group -> VLAN, the map that gives every virtual NIC its tag.
        # Standard-vSwitch groups are named per host, so they're keyed by
        # host; distributed ones are keyed by their global port group key.
        pg_vlan: dict[tuple[str, str], int] = {}
        dvpg_vlan: dict[str, int] = inv["dvpg_vlan"]

        tag_rows: list[tuple[str, int, str | None, str]] = []
        # every address of each VM NIC, with its adapter's label (#579)
        addr_rows: list[tuple[str, str, str | None]] = []
        addr_macs: list[str] = []

        def tag(mac: str | None, vid: int | None, pgname: str | None) -> None:
            """Record a NIC's port group VLAN. VLAN 0 means the vSwitch
            doesn't tag, which is the absence of evidence, not evidence of
            VLAN 0 — the physical switch port decides, so say nothing.
            Buffered so the whole set lands as a refresh-by-replace below:
            a port group moved to untagged (or a deleted VM's MAC) must
            leave the table, not linger as an upsert-only stray."""
            nonlocal n_tags
            if not mac or vid is None or vid == NO_VLAN:
                return
            tag_rows.append((mac.lower(), vid, pgname, NAME))
            n_tags += 1

        live_hosts: set[str] = set()
        stored: dict[str, str] = {}   # vCenter name -> the name it writes

        def resolve(vc_name: str) -> str:
            """The name to write a vCenter object under. A row this
            collector owns is written in place under the name normalize
            gave it: written under vCenter's spelling instead, it came back
            as a duplicate every poll, and each merge re-created the row
            under a new id. Another collector's row is left alone: as the
            collector contract says, write your own name and let normalize
            merge it by source priority."""
            if vc_name not in stored:
                found = _stored_row(conn, vc_name)
                stored[vc_name] = (found["name"] if found is not None
                                   and found["source"] == NAME else vc_name)
            return stored[vc_name]

        def names_of(vc_name: str) -> set[str]:
            """Every name a retirement pass must treat as still reported:
            vCenter's spelling, its canonical form (as the LibreNMS and
            UniFi prunes match), and the name it was written under."""
            return {vc_name, canonical_name(vc_name), resolve(vc_name)}

        # by canonical name, which several hosts can share: the ports they
        # have, and the device rows they're on. None for a name with a host
        # whose ports vCenter can't tell now.
        host_ports: dict[str, tuple[set[str], set[str]] | None] = {}
        for host in inv["hosts"]:
            # pg_vlan and live_hosts stay keyed by vCenter's spelling: the
            # VMs below look them up by the name vCenter gives their host
            vc_name, config, hw = host["name"], host["config"], host["hardware"]
            name = resolve(vc_name)
            status = "up" if host["state"] == "connected" else str(host["state"])
            network = config.network if config else None
            pnics = (network.pnic or []) if network else []
            vnics = (network.vnic or []) if network else []
            for pg in ((network.portgroup or []) if network else []):
                if pg.spec:
                    pg_vlan[(vc_name, pg.spec.name)] = pg.spec.vlanId
            # cores and RAM ride along as identity (#44): a card's
            # "8c · 32 GB" line, stable facts vCenter caches even for
            # a host that isn't answering
            cpu_info = getattr(hw, "cpuInfo", None) if hw else None
            dev_id = db.upsert_device(
                conn, name=name, source=NAME, role="hypervisor",
                vendor=hw.systemInfo.vendor if hw else None,
                model=hw.systemInfo.model if hw else None,
                cpus=getattr(cpu_info, "numCpuCores", None) if cpu_info else None,
                mem_bytes=getattr(hw, "memorySize", None) if hw else None,
                os=f"esxi {config.product.version}" if config else "esxi",
                mgmt_ip=(vnics[0].spec.ip.ipAddress if vnics else None),
                status=status,
            )
            n_hosts += 1
            live = host["state"] == "connected"
            if live:
                db.record_boot(conn, name, NAME, ref=host.get("moid"),
                               booted_at=_epoch(host.get("boot_time")))
            if live:
                live_hosts.add(vc_name)

            # Interface IDENTITY (names, MACs, addresses) is recorded even
            # for a disconnected host: vCenter keeps its last-known config,
            # MACs don't change, and those MACs are how a switch port full
            # of this host's traffic gets identified. Interface LIVENESS
            # (speed, oper status) is only trustworthy while connected —
            # omitted otherwise, and omitted means "no opinion", so the
            # last good values stand rather than being overwritten by
            # stale ones.
            for pnic in pnics:
                db.upsert_interface(
                    conn, device_id=dev_id, name=pnic.device, mac=pnic.mac,
                    speed_bps=(pnic.linkSpeed.speedMb * 1_000_000
                               if live and pnic.linkSpeed else None),
                    oper_status=(("up" if pnic.linkSpeed else "down")
                                 if live else None),
                )
            # vmkernel ports (vmk0 management, vMotion, storage...). Their
            # MACs — not the pnic's burned-in ones — are what the switch
            # learns when the host talks, so a port carrying them identifies
            # a hypervisor uplink even while CDP/LLDP is silent (ESXi only
            # reports a neighbor for ~60s after each advertisement, so the
            # hint genuinely lapses between polls).
            for vnic in vnics:
                db.upsert_interface(
                    conn, device_id=dev_id, name=vnic.device,
                    mac=(vnic.spec.mac if vnic.spec else None),
                    ip=(vnic.spec.ip.ipAddress
                        if vnic.spec and vnic.spec.ip else None),
                    oper_status="up" if live else None,
                )
                dvp = getattr(vnic.spec, "distributedVirtualPort", None) \
                    if vnic.spec else None
                if dvp is not None:
                    tag(vnic.spec.mac, dvpg_vlan.get(dvp.portgroupKey),
                        dvp.portgroupKey)
                elif vnic.portgroup:
                    tag(vnic.spec.mac if vnic.spec else None,
                        pg_vlan.get((vc_name, vnic.portgroup)), vnic.portgroup)
            # a connected host has ports of both kinds, or vCenter couldn't
            # reach it: an empty list is one that vCenter can't read. Another
            # collector's row for the host can be apart from the one written
            # above, until normalize merges the two.
            known = host_ports.setdefault(canonical_name(vc_name), (set(), set()))
            if not (live and pnics and vnics):
                host_ports[canonical_name(vc_name)] = None
            elif known:
                known[0].update(p.device for p in (*pnics, *vnics))
                known[1].update(names_of(vc_name))

            for hint in host["hints"]:   # empty unless the host is live
                neighbor = None
                port = None
                if hint.lldpInfo:
                    params = {p.key: p.value for p in (hint.lldpInfo.parameter or [])}
                    neighbor = params.get("System Name") or hint.lldpInfo.chassisId
                    port = hint.lldpInfo.portId
                elif hint.connectedSwitchPort:
                    neighbor = hint.connectedSwitchPort.devId
                    port = hint.connectedSwitchPort.portId
                if neighbor and port:
                    db.upsert_link(conn, a_device=name, a_interface=hint.device,
                                   b_device=str(neighbor), b_interface=str(port),
                                   source="vsphere-hint")
                    n_hints += 1
        # the last poll's hints of a host that vCenter knows by an alias are
        # under the device's own name (#286)
        own = stored_name_resolver(conn)

        def hint_devices(dev: str, port: str | None = None) -> tuple[str | None, str | None]:
            """The names that hold the hints of a removed host, or of a port
            removed from it: its own, and the device's. Two hosts can be one
            device: the device's name then counts only if vCenter says that
            no other host of it has the port."""
            shared = any(own(h) == own(dev) and (port is None or p is None or port in p[0])
                         for h, p in host_ports.items())
            return tuple(None if shared and n == own(dev) else n for n in (dev, own(dev)))

        # a port removed from its host leaves the model (#279), with its
        # uplink hint, which would stay for a day. The table has no source
        # column: a port with a value that this collector never writes is
        # one that another collector reports too (LibreNMS over SNMP uses
        # the same names), and stays.
        for has, rows in filter(None, host_ports.values()):
            for dev in rows:
                for i in conn.execute(
                        "SELECT id, name FROM interfaces "
                        "WHERE (name GLOB 'vmnic[0-9]*' OR name GLOB 'vusb[0-9]*' "
                        "       OR name GLOB 'vmk[0-9]*') "
                        "AND COALESCE(ifindex, admin_status, description, ip6, "
                        "             in_bps, out_bps) IS NULL "
                        "AND device_id = (SELECT id FROM devices WHERE name = ?)",
                        (dev,)).fetchall():
                    if i["name"] in has:
                        continue
                    conn.execute("DELETE FROM interfaces WHERE id = ?", (i["id"],))
                    conn.execute(
                        "DELETE FROM links WHERE source = 'vsphere-hint' "
                        "AND ((a_device IN (?, ?) AND a_interface = ?) "
                        "  OR (b_device IN (?, ?) AND b_interface = ?))",
                        (*hint_devices(dev, i["name"]), i["name"]) * 2)

        vms = []
        # by canonical name, which several VMs can share: the adapters they
        # have, and the device rows they're on. None for a name with a VM
        # that vCenter can't read.
        adapters: dict[str, tuple[set[str], set[str]] | None] = {}
        network_roles = {"firewall", "switch", "router", "ap", "hypervisor"}
        for vm in inv["vms"]:
            vc_vm, config, vc_host = vm["name"], vm["config"], vm["host"]
            vm_name = resolve(vc_vm)
            host_name = resolve(vc_host) if vc_host else None
            # powerState is only trustworthy while the owning host answers:
            # a notResponding host's VMs are cached values, and writing them
            # with a fresh last_seen would make the merge's freshest-status-
            # wins prefer the stale report over the device's own collector.
            # Same identity-vs-liveness split as the host pnics above.
            host_live = vc_host in live_hosts
            status = ("up" if vm["power"] == "poweredOn" else "down") \
                if host_live else None
            # by any spelling: a firewall its own collector calls "fw1" is
            # still that device when vCenter calls the VM "FW1"
            existing = _stored_row(conn, vc_vm)
            if existing and existing["role"] in network_roles:
                vm_name = existing["name"]
                # a monitored network device that happens to be a VM (a
                # virtualized firewall): contribute placement + liveness
                # only — never claim ownership or overwrite its richer
                # identity from its own collector (vsphere runs last, so
                # a full upsert here would always win)
                vm_id = None
                if status is not None:
                    conn.execute(
                        "UPDATE devices SET parent = ?, status = ?, last_seen = ? "
                        "WHERE name = ?",
                        (host_name, status, db.now(), vm_name))
                else:  # placement is identity; liveness stays no-opinion
                    conn.execute("UPDATE devices SET parent = ? WHERE name = ?",
                                 (host_name, vm_name))
            else:
                vm_id = db.upsert_device(
                    conn, name=vm_name, source=NAME, role="vm", parent=host_name,
                    mgmt_ip=vm["ip"],
                    os=(config.guestFullName if config else None),
                    status=status,
                )
            # vNIC MACs matter beyond inventory: a switch port learning
            # them proves the cable leads to this VM's HOST, which is how a
            # hypervisor uplink gets identified when LLDP/CDP is silent (see
            # normalize._place_endpoints_and_infer). The port group VLAN is
            # collected for EVERY guest, including network-role ones — a
            # firewall can't see its own tags, so this is the only source
            # for them. Interface rows are still skipped there; that guest's
            # own collector owns them, under their real names.
            hardware = config.hardware.device if config else []
            nics = [(d, d.deviceInfo.label if d.deviceInfo else f"vnic{d.key}")
                    for d in hardware if isinstance(d, inv["ethernet_card"])]
            # every VM has some hardware: an empty list is a VM that vCenter
            # can't read, not one without adapters. Another collector's row
            # for the VM can be apart from the one written above, until
            # normalize merges the two.
            known = adapters.setdefault(canonical_name(vc_vm), (set(), set()))
            if not hardware:
                adapters[canonical_name(vc_vm)] = None
            elif known:
                known[0].update(label for _, label in nics)
                known[1].update((vm_name, existing["name"] if existing else vm_name))
            for d, label in nics:
                if not d.macAddress:
                    continue
                port = getattr(d.backing, "port", None)
                if port is not None:
                    tag(d.macAddress, dvpg_vlan.get(port.portgroupKey),
                        port.portgroupKey)
                elif getattr(d.backing, "deviceName", None):
                    tag(d.macAddress,
                        pg_vlan.get((vc_host, d.backing.deviceName)),
                        d.backing.deviceName)
                if vm_id is not None:
                    db.upsert_interface(
                        conn, device_id=vm_id, name=label,
                        mac=d.macAddress,
                        oper_status=("up" if d.connectable
                                     and d.connectable.connected else "down"),
                    )
                else:
                    # This guest's own collector owns its interfaces under
                    # their real names, so retract any vCenter-labelled row
                    # we created back when that collector wasn't configured
                    # yet. Without this, adding (say) the firewall
                    # integration to a working install leaves "Network
                    # adapter 1..6" alongside vmx0..5 forever — and adding
                    # integrations later is exactly what the README invites.
                    conn.execute(
                        "DELETE FROM interfaces WHERE name = ? AND device_id = "
                        "(SELECT id FROM devices WHERE name = ?)",
                        (label, vm_name))
            # every address the guest tools report, on each NIC, for the
            # address lists (#579): shown, never judged. A NIC the guest
            # reports with no address has none now
            labels = {getattr(d, "key", None): label for d, label in nics}
            for mac, key, ips in vm.get("net") or []:
                addr_macs.append(mac)
                addr_rows += [(mac, ip, labels.get(key)) for ip in ips]
            vms.append({"name": vc_vm, "host": vc_host,
                        "power": str(vm["power"])})
            n_vms += 1
        # an adapter removed from its VM leaves the model (#273). The table
        # has no source column: only vCenter's label tells these rows from
        # the interfaces that another collector reports for the guest.
        for labels, rows in filter(None, adapters.values()):
            for dev in rows:
                gone = [(i["id"],) for i in conn.execute(
                    "SELECT id, name FROM interfaces WHERE name LIKE 'Network adapter %' "
                    "AND device_id = (SELECT id FROM devices WHERE name = ?)", (dev,))
                    if i["name"] not in labels]
                conn.executemany("DELETE FROM interfaces WHERE id = ?", gone)
        db.save_raw(conn, source=NAME, endpoint="vms", payload=vms)
        n_addrs = db.save_addresses(conn, source=NAME, how="guest",
                                    rows=addr_rows, macs=addr_macs)
        # vnic_vlans was upsert-only: a port group moved to untagged left
        # its old vid row forever (tag() skips NO_VLAN, so nothing
        # overwrote it), and deleted VMs' MACs kept re-emitting phantom
        # port_vlans through _apply_vnic_vlans. Refresh-by-replace, scoped
        # to this collector's rows. The guard is the walk itself: if the
        # host/VM views yielded inventory, an empty tag set is the truth
        # (no tagged port groups), not a hiccup.
        if n_hosts or n_vms:
            conn.execute("DELETE FROM vnic_vlans WHERE source = ?", (NAME,))
            conn.executemany(
                "INSERT OR REPLACE INTO vnic_vlans (mac, vid, portgroup, source) "
                "VALUES (?, ?, ?, ?)", tag_rows)
        # retire VMs vSphere no longer has — deleted guests must not
        # haunt the inventory. Only rows this collector owns; role='vm'
        # also catches orphaned rows whose parent went NULL. Never prune
        # on an empty listing: a vCenter hiccup returning zero VMs must
        # not wipe the inventory (an actually-empty lab keeps its truth
        # on the first poll after a VM really existed).
        # Compare every form a stored row can carry (names_of): vCenter's
        # spelling alone deleted an FQDN-named VM's canonical row each poll.
        seen = sorted(set().union(*(names_of(v["name"]) for v in vms)))
        if seen:
            where = (f"source = ? AND (parent IS NOT NULL OR role = 'vm') "
                     f"AND name NOT IN ({','.join('?' * len(seen))})")
            gone = [r[0] for r in conn.execute(
                f"SELECT name FROM devices WHERE {where}", (NAME, *seen))]
            conn.execute(f"DELETE FROM devices WHERE {where}", (NAME, *seen))
            # ...with their link rows (#549)
            forget_links(conn, gone)
        # retire hosts vCenter no longer reports, with their interfaces
        # (cascade) and uplink hints. Same empty-listing guard as the VMs.
        host_names = sorted(set().union(*(names_of(h["name"])
                                          for h in inv["hosts"])))
        if host_names:
            marks = ",".join("?" * len(host_names))
            gone = [r["name"] for r in conn.execute(
                "SELECT name FROM devices WHERE source = ? AND role = 'hypervisor' "
                f"AND name NOT IN ({marks})", (NAME, *host_names))]
            for name in gone:
                conn.execute(
                    "DELETE FROM links WHERE source = 'vsphere-hint' "
                    "AND (a_device IN (?, ?) OR b_device IN (?, ?))",
                    hint_devices(name) * 2)
                conn.execute("DELETE FROM devices WHERE name = ? AND source = ?",
                             (name, NAME))
                forget_links(conn, [name])
        return (f"{counted(n_hosts, 'host')}, {counted(n_vms, 'vm')}, "
                f"{counted(n_hints, 'uplink hint')}, {counted(n_tags, 'vnic vlan')}"
                + (f", {counted(n_addrs, 'guest address', 'guest addresses')}" if n_addrs else ""))


register(VsphereCollector())
