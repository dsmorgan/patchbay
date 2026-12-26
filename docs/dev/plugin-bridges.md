# Bridges and pass-throughs

How a collector reports powerline and MoCA adapters, wireless bridges, and media converters. This is
part of the [plugin contract](../collectors.md).

## Pass-throughs

Some gear works as an invisible cable: a powerline or MoCA pair, a wireless bridge, a media
converter. The switch learns every host behind the far end on one port. Report the two ports that
are the ends of each one, in either order:

```python
db.save_passthroughs(conn, source=NAME, rows=[
    ("adapter-a", "eth", "adapter-b", "eth"),
])
```

patchbay finds the switch port that is cabled to one end, and places the hosts that the switch
learns there at the other end:

```
sw1 1/0/5 ── eth [adapter-a] ~~~ [adapter-b] eth ── hosts
```

Don't place those hosts yourself. Their MAC entries belong to the source that reads the switch, and
an endpoint that you write looks as if it was seen now.

- **Pass every pair on each call.** `[]` removes them, and `None` keeps them. Rows expire 2 hours
  after your last call. A row with an unknown port (`"?"` or empty), or with the same port at both
  ends, is skipped.
- **Write the adapters** with `db.upsert_device`. Nothing is placed at an end that is on no device.
  The pass-through of a device that is down stays after your last call.
- **The cable to the switch:** report it as a [link](plugin-links.md#replace-your-links) if you know
  it. Otherwise the user adds it on **Settings**, and a cable there wins over any that a source
  reports to that end.
- **To draw the path between the adapters**, also report a link between two ports that aren't ends
  of the pass-through, such as their radio ports.
- **Nothing is placed** through a pair while both of its ends are cabled, more than one switch port
  is left, the switch port also has a cable to something else, or one of its ends has more than one
  peer.
- **A device that patchbay already knows**, by the MAC of one of its interfaces, isn't placed. The
  user can add its cable on **Settings**.
- **A host that leaves the switch's MAC table** keeps its place, with its last-seen time. When the
  pass-through or its cable goes or moves, the hosts lose the place, and keep their names and
  addresses.
- **A host that another switch places** on a port of its own stays there, and a wireless client of
  an access point behind the far end stays on it.
- **Known limit:** a wired place that another collector reports on a switch behind the pair, with no
  MAC-table row, gives way to the far end, unless a cable to that switch is known.

## A bridge-wide MAC list is not a MAC table

Some bridges, such as powerline adapters, mesh nodes, and media bridges, list the MACs that they
bridge without saying which of their ports learned each one. Don't pass such a list to
`save_mac_table`, not on one of the adapter's ports and not on a port that you make up. patchbay
could then infer an unmanaged switch behind the adapter, and move your access points and switches
onto it.

Instead, report what you know about the cabling, and keep the list as a raw payload, which no page
reads. For example, `plc-a` bridges two MACs over its powerline peer `plc-b`, and you wrote both
adapters with `db.upsert_device`:

```python
# {"adapter": "plc-a", "bridged": ["02:00:5e:00:53:01", "02:00:5e:00:53:02"]}
db.save_raw(conn, source=NAME, endpoint="bridge-info", payload=bridge_info)
# the two ports that are the ends of the powerline: switches learn the hosts
db.save_passthroughs(conn, source=NAME, rows=[("plc-a", "eth0", "plc-b", "eth0")])
# only if you know which switch port the adapter is on
db.save_links(conn, source=NAME, rows=[("plc-a", "eth0", "sw1", "1/0/5")])
```

patchbay then places the hosts that `sw1` learns on `1/0/5` behind `plc-b`.
