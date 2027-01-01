# ADR-0010 — Authoritative declarations and endpoint traversal

*Status: proposed · Issue: [#760](https://github.com/dsmorgan/patchbay/issues/760)*

## Context

patchbay normally trusts what a source reports over what an operator declares:

- A **Cables** entry loses a port when live discovery reports another cable
  there. The live row wins, and the declaration is dropped with a warning.
- A **Same device, different name** alias rewrites references, but it does not
  merge or retire a device row that a source keeps reporting. A collector that
  materialises a synthetic node (for example an Omada STP bridge) leaves an
  orphan node on the map beside the real device.
- An endpoint placed on a port stays on that port even when a declared cable
  proves the port belongs to another device. With a powerline chain, the
  endpoints behind an AP port may need to pass through devices whose ports are
  already used by explicit cables until they reach a device with a free port.

Operators need a way to say "I know better than what's reported" without
changing patchbay's default behaviour.

## Decision

### 1. Per-entry Authoritative flags

**Cables** and **Aliases** entries gain an optional boolean `authoritative`
(default false), editable as a checkbox on **Settings** and as
`authoritative = true` in the settings file. Environment variables keep their
existing syntax and are never authoritative.

- An authoritative cable wins over conflicting live discovery on either end.
  The conflicting live rows are hidden from links/map/placement/alerts and
  `known_cables`, and a warning is recorded on Settings, the affected device
  page, and MCP answers. Removing the declaration or flag lets live evidence
  win again on the next poll.
- An authoritative alias hard-merges the aliased device row into its canonical
  device, moving interfaces and references and retiring the duplicate row.
  Core normalisation prunes it again on each poll while the flag remains;
  removing the flag lets the source's row return.

### 2. Endpoint traversal along explicit connections

When an authoritative cable has endpoints on one of its ports, normalisation
moves host endpoints across the cable to the far device. At each reached
device, free physical ports are those in no link, known cable, endpoint, or
alert use, excluding management, mirror, stack, and LAG-member ports.

- If the device has a free port and is not marked `pass_through`, endpoints
  stop there, placed on the first up free port in natural name order.
- Otherwise, traversal continues over explicit, non-inferred links (declared,
  LLDP/controller, cable/powerline; not `fdb-uplink` or `fdb-inference`),
  excluding the incoming port and avoiding cycles, using a deterministic
  breadth-first search with natural name ordering. NetworkX builds the
  adjacency graph.
- Endpoint MACs that belong to a known device interface are retracted rather
  than placed as hosts downstream.
- A per-device setting, `device_traversal` (Settings > Devices, rows of
  `device` + `pass_through`, default off), marks a device that passes
  endpoints through even when it has a free port.
- Moves are tracked in `authoritative_hosts`, like `passthrough_hosts`, and
  re-evaluated each normalise. Removing the authoritative cable, or changing
  the chain, restores or re-homes the tracked endpoints on the next poll.

### 3. MCP graph access

A read-only `graph` MCP tool exposes the physical topology as a NetworkX graph:
full graph, node-type filter, shortest path between `source` and `target`, or
a neighbourhood around a node (`around`, `depth`, optional
`include_adjacent`). Node and edge models are typed and bounded, and existing
`device`, `links`, and `routed` answers stay unchanged.

## Consequences

- Operators can override wrong live topology data explicitly, with visibility
  into conflicts and moved placements.
- Default behaviour is unchanged unless a declaration is marked authoritative
  or a device opts into pass-through.
- `networkx` becomes a runtime dependency; traversal remains deterministic and
  bounded to explicit links.
- New settings and tables are stored in the database and settings file, so
  backups, restores, exports, and history carry them. Device renames rewrite
  `device_traversal` and tracked moves.
