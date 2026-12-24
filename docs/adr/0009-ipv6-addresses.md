# ADR-0009 — IPv6 addresses, scopes, and global address filters

*Status: proposed (draft, not yet accepted)*

## Context

Patchbay lists every address a source reports for a MAC: the endpoint row's
address, `address_sightings`, and the further addresses in `nic_addresses`
(#579). That model grew from IPv4 data and treats link-local IPv6 addresses
as uninteresting, because every IPv6 interface has one. Real networks now
return both families in the same listings:

- OPNsense's Dnsmasq lease listing returns IPv4 and IPv6 leases together.
  An IPv6 row written through the endpoint path overwrote the endpoint's IPv4
  address.
- IPv6 privacy addresses rotate, so one MAC can accumulate thousands of
  historical addresses.
- Link-local addresses are useful to show with a label, but noisy in drift.
- The same scope choices apply to every source, not to one collector.

## Decision

1. **Address scopes are shared.** Every listed address gets one scope:
   - `ipv4-private`: RFC 1918
     ([RFC 1918](https://www.rfc-editor.org/rfc/rfc1918))
   - `ipv4-link-local`: 169.254.0.0/16
     ([RFC 3927](https://www.rfc-editor.org/rfc/rfc3927))
   - `ipv4-public`: remaining listed IPv4 unicast; special-purpose ranges are
     checked against the
     [IANA IPv4 Special-Purpose Address Registry](https://www.iana.org/assignments/iana-ipv4-special-registry/iana-ipv4-special-registry.xhtml)
   - `ipv6-link-local`: fe80::/10
     ([RFC 4291 §2.5.6](https://www.rfc-editor.org/rfc/rfc4291))
   - `ipv6-ula`: fc00::/7
     ([RFC 4193](https://www.rfc-editor.org/rfc/rfc4193))
   - `ipv6-global`: remaining listed IPv6 unicast; special-purpose ranges are
     checked against the
     [IANA IPv6 Special-Purpose Address Registry](https://www.iana.org/assignments/iana-ipv6-special-registry/iana-ipv6-special-registry.xhtml)

   Loopback, unspecified, and multicast addresses remain unlisted.

2. **Global database settings choose the filters.** Two ADR-0005 settings
   have no environment variables:
   - `address_scopes`: which scopes the address lists show (default all).
   - `address_drift_scopes`: which scopes count in drift and address holders
     (default all except the two link-local scopes).

   They apply to every source, including OPNsense and future plugins, and
   to every surface that lists or judges addresses: device, client, and guest
   pages, search, snapshots, MCP, and drift.

3. **IPv6 leases are kept without overwriting IPv4.** Lease backends combine
   their answers; IPv4 leases keep the endpoint address and sightings, while
   IPv6 leases never replace an endpoint's `ip`. IPv6 leases are recorded in
   `nic_addresses` under the `lease` kind so they appear in the address lists
   and merge with other sources by MAC. They are not recorded as sightings:
   OPNsense takes their MAC from the client's DUID, which can belong to
   another network card of the same host, so drift should not judge them.

4. **The lists group by scope and keep only current privacy addresses.**
   The `+N` popover groups addresses by scope with counts. Privacy addresses
   rotate out through the existing per-poll replacement and `ENDPOINT_TTL`
   aging; no separate history table is added. The scope filter runs before
   counting and listing.

## Consequences

- A device with both IPv4 and IPv6 leases shows both; IPv4 no longer
  disappears when an IPv6 row arrives later.
- Link-local addresses are visible by default with their scope, but drift
  ignores them unless the operator adds them to `address_drift_scopes`.
- Users can hide scopes they do not want in address lists without changing
  what drift judges, and vice versa.
- Hostwatch's cumulative history and rotating IPv6 privacy addresses are not
  imported wholesale; a future collector needs a freshness window and must
  keep reverse-DNS names out of drift as DHCP hostnames.

## Open questions

- Whether to use OPNsense Hostwatch as an additional address source, with a
  last-seen window and its own privilege documentation.
- Whether MAC-less DHCPv6 leases should be linked by client-id/IAID or by an
  IP-to-MAC fallback.
