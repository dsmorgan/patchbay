# Add support in patchbay's own code

How to add a vendor quirk, a config parser, or a built-in collector. A plugin needs none of this:
see [Writing a collector](../collectors.md).

A switch, router, or access point that LibreNMS and Oxidized support needs no code here. Its config
history, topology, load, and status work, and its VLANs come from SNMP and declarations until there
is a parser.

## Vendor quirks

Each of these is a table entry, and never a condition in the code:

| Quirk | Where |
|---|---|
| A speed that wraps at 32 bits, such as 10G as 1410065408 | `WRAPPED_SPEED` in `collectors/librenms.py` |
| A device's role, from its type in LibreNMS | `TYPE_ROLE` in `collectors/librenms.py` |
| A role for an operating system whose type says too little | `OS_ROLE` in `collectors/librenms.py` |
| VLANs in a switch's config | `PARSERS` in `collectors/oxidized.py`, by the Oxidized model's name |

[Device roles](plugin-devices.md#device-roles) describes the roles.

## Write a config parser

`parse_ironware` (Brocade and Ruckus FastIron) and `parse_netgear` (Netgear M4300) are the ones to
copy. A parser is one function without side effects. It takes the config's text and returns three
things:

```
({vid: name}, [(port, vid, tagged)], [(port, role, detail)])
```

- **Parse defensively.** A parser that returns nothing keeps the last good data. The collector
  stores why it couldn't read a node (`unread_nodes`), and the pages and the MCP `device` tool say
  so beside the old VLANs.
- **Clip to what exists.** A trunk that allows "all" VLANs carries the ones in the VLAN database.
- **Return a role only if the config makes it certain.** On a port with no VLAN and without the role
  `routed` or `no-vlan`, the map lets every VLAN pass. `lag-member`, `stacking`, and `vlans-hidden`
  keep a port from being offered as a spare. [Port roles](plugin-links.md#port-roles) lists them
  all.
- **Mark a stack port only where stacking is on.** A standalone switch can list default stack ports
  that work as data ports.
- **`vlans-hidden`** is for a port that can learn VLANs that its config doesn't show, such as
  through GVRP or MVRP. The Netgear parser assumes MVRP only if the config has `mvrp` both for the
  switch and for the port.

A port with a tagged VLAN is a *trunk*, one with only untagged VLANs is *access*, and one that
routes is *routed*. Fold vendor words such as general, dual-mode, and hybrid into the first two.

## Add a built-in collector

First consider a plugin, which needs no change here. A built-in collector follows the same
[contract](../collectors.md), and also needs:

1. A module in `src/patchbay/collectors/` with `name`, `kind`, `title`, `configured()`, and
   `collect()`, which calls `register()` at import. Add it to the import in `built_in_collectors`.
1. Its title, address, and credential in `SOURCES` (`sources.py`), and the fields in
   `config.Settings`. Its address and credential also get variables, because an
   install without sign-in reads its sources from the env file. Add no other environment variable
   ([ADR-0005](../adr/0005-settings.md)).
1. Its inputs in `source_view.py`, and its **Test connection** read in `source_check.py`.
1. Every path that it may request, on the list in `tests/test_read_only.py`.
1. A sanitized fixture and tests: see [Test a collector](plugin-testing.md).

Pass `verify=settings.verify_for("<name>")` to every client that it opens, because each source has
its own certificate check, and don't follow redirects, which can carry the credential to another
server. Go by a source's kind and never by its name: `tests/test_plugin_contract.py` fails
otherwise.
