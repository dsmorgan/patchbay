# Hosts and addresses

How a collector reports wireless clients, leases, ARP and DNS records, and the other addresses that
hosts have. This is part of the [plugin contract](../collectors.md).

## Wireless clients

Write each connected client with `db.upsert_endpoint`, with its access point as `device` and the
wireless network's name as `interface`. Leave `device` out, or pass `None`, when you don't know the
access point. Then call `db.retire_clients` once, with the MACs of all of them.

A client that isn't in `keep` leaves your access points, and also the place where you listed it at
your last call, such as an access point that another source owns, or a router with Wi-Fi. It keeps
its name and address. It stays where it is in these cases:

- It has moved since, for example to a switch port.
- Another source listed it, with an access point, in its own `db.retire_clients` call in the last 2
  hours, or in the last two poll intervals if those are longer. It leaves at your first call after
  that source drops it too.

## Address sightings

An endpoint row keeps one address for each MAC, from whichever source wrote last. A collector that
reads addresses, such as a firewall's ARP table or DHCP leases, or a wireless controller's client
list, also records each listing, once per poll:

```python
db.save_sightings(conn, source=NAME, kind="lease",
                  rows=[(mac, ip, hostname) for each lease])
```

| `kind` | The source knows the address from |
|---|---|
| `lease` | an active DHCP lease |
| `static` | a DHCP static mapping |
| `arp` | an ARP or neighbor entry |
| `client` | a controller's client list |

Drift chooses each address's holder from the current sightings, in that order. So a Wi-Fi bridge
whose MAC ARP shows at every address behind it doesn't take those addresses from their leases. A
source that writes endpoints without sightings still counts, after every kind. The MCP `find` tool
and the live counts on **VLANs** also read every sighted address.

A MAC can have several addresses. For each MAC in `rows`, the call deletes your earlier sightings of
that kind at addresses that are no longer listed. A MAC that you don't list keeps its sightings
until they age out, after 7 days.

`hostname` is optional: the DHCP name of the device, as the lease or the controller's DHCP hostname
field reports it, or as a static mapping sets it. Never pass a controller's client alias, a
reverse-DNS name, or a name that IPAM supplied. `save_sightings` ignores any hostname on an `arp`
sighting. Drift compares IPAM's hostname with the one that the address's holder reported, in the
same kind order, and compares none if the holder reported none. The endpoint's own `hostname` stays
the display name, so a controller's alias can still name the device there.

## DHCP and DNS servers

A source of kind `dhcp-dns` writes what it has like this. `ExampleDhcp` in
`tests/example_plugins.py` does all of it:

| It has | Write |
|---|---|
| an active lease | `db.upsert_endpoint` with the MAC, address, and client's name; a `lease` [sighting](#address-sightings); and an address row with only `ip` and `"state": "dhcp"` |
| a reservation | a `static` sighting, and an address row with `"state": "reserved"`, the name, and the MAC |
| a DNS record for an address | an address row with `"state": "used"` and the name |
| a DHCP range | its network, with `db.save_subnets` |

The address rows are for `db.save_ipam_addresses`. **Drift** compares them with the network:

- **Without a row for each lease, every dynamic client shows as missing from IPAM.** Leave the name
  and the MAC out of that row. The client chooses its name, and the address goes to another client
  later, so either would show as a conflict.
- Pass one row for each address: its reservation, or else its DNS record, or else its lease. If
  several names have one address, choose one.
- A DNS record or a reservation that nothing answers at shows as documented but not seen. A lease
  doesn't.
- When someone also runs an address manager, its record of an address wins, and your sightings still
  count as what's live. So drift shows where the two differ.
- Don't write a DNS record as a sighting or an endpoint: it doesn't say that a device is there.

## Further addresses

A host can have more addresses than the ones that drift judges, such as a VM's second IPv4 address
or a phone's temporary IPv6 addresses. Record them once per listing per poll:

```python
db.save_addresses(conn, source=NAME, how="ndp",
                  rows=[(mac, ip) for each neighbor])
```

`how` says how the source knows the address: `guest` (a VM's guest tools, through the hypervisor;
pass the adapter's label as a third item, `nic`), `client` (a wireless controller's client list),
`ndp` (a firewall's IPv6 neighbor table), or `lease` (a firewall's IPv6 leases).

Only the address lists read them: the **+N** beside an address on the pages and in snapshots, and
the `addresses` field of the MCP `find` and `device` tools. Drift, placement, the maps, and every
count never do. Write an address that drift should judge as a sighting instead. The lists also show
the addresses of sightings and endpoints, each under the MAC that holds the address. An address that
you report both ways shows once.

For each MAC in `rows`, and each MAC in `macs` (one that your source answered for with no address),
the call deletes your earlier rows of that kind at addresses that are no longer listed. A MAC that
you don't list keeps its rows for up to 7 days. Leave a MAC out when your source says nothing about
it. The call skips link-local (`fe80::/10`, `169.254.0.0/16`), loopback, multicast, and unspecified
addresses, strips a prefix or an IPv6 zone, and stores the short form.
