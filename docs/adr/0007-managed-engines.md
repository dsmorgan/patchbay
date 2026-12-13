# ADR-0007 — Managed engines, and what patchbay may write to

*Status: proposed (2026-12-12) · Issue: [#349](https://github.com/dsmorgan/patchbay/issues/349) · Plan: [install and lifecycle](../plan/install-lifecycle.md), decision 1*

## Context

patchbay is read-only, permanently: nothing it runs changes a network
device. Phases 3 and 4 of the plan add writes to software that isn't a
network device, and patchbay starts to hold SNMP and device login
credentials. That is the largest change in scope so far, so the boundary
comes before the first write.

## Decision

patchbay writes to three kinds of target, and to nothing else.

| Target | patchbay may |
|---|---|
| **Network devices** | Nothing, ever. A native collector runs only the read commands on a list for each platform. The engines run only their own read commands. |
| **Managed engines**: the monitoring and config backup engines that the stack runs for patchbay | Create, change, and remove the devices, credentials, and settings that patchbay owns. |
| **External engines**: a LibreNMS or Oxidized that you run yourself | Read only. The one exception is today's pin of devices to their DNS addresses (`overwrite_ip`), and the rediscovery request. Both change a setting in LibreNMS, never a device. |

patchbay's own database, key file, backups, and snapshots are its own, and
it writes them freely.

### What a managed engine allows

- **The monitoring engine, through its API:** add and remove devices,
  set their SNMP credentials, set the IP override, and queue a
  rediscovery. patchbay changes only devices on its own list. A device that
  someone added in the engine by hand stays untouched until you adopt it.
- **The config backup engine, through the shared volume:** the device list
  and the engine's config. patchbay never overwrites a hand-written config,
  and it never writes to the engine's git repository, which it only reads.
- **A request volume:** rotation requests and token acknowledgments, so no
  container needs the engine's database password.
- **No Docker socket** for any container. The socket is root on the host.

### Managed or external

The stack decides, and you can't set it by accident. An engine is managed
only when it wrote its address and token into the private volume that the
stack file shares with patchbay. A source entry that you type is external,
however it is named. **Settings** shows managed engines by role, with no
credential to enter and nothing to delete, and shows external ones as
sources, as today. Where a saved entry points at the built-in engine through
its alias, **Ops** offers to switch it to managed. Device sections on
**Settings** are read-only toward external engines.

### Credentials

- **Device credentials are settings** under [ADR-0005](0005-settings.md):
  encrypted in the database with the key file, shown once and never again,
  left out of exports, and recorded in the history without the secret. They
  cover SNMPv2c, SNMPv3, and device logins.
- **Credentials that the engines generate for each other are not
  settings.** The API token and the database password live in private
  volumes. The UI never shows them. The history records a rotation, never a
  value.
- **The engines hold copies.** The monitoring engine keeps each device's
  SNMP credential in its database, and the config backup engine reads the
  login from a file that patchbay writes, readable by the engine's user
  alone. patchbay can't prevent the engine from storing what it needs. Anyone
  who can read the engine's volumes or the data directory and key file can
  read the credentials.
- **They appear nowhere else:** not in a log, a page, an export, a snapshot,
  a support bundle, a backup without the key file, or an MCP answer. MCP
  stays read-only and has no tool that returns a credential.

### Keeping each write narrow

Each new write has one entry on the list that `tests/test_read_only.py`
checks, in the change that adds it. A request that isn't on the list fails
the test. A write that you start in the UI needs a signed-in session and the
existing cross-origin check.

## Why

- **Read-only toward devices is the promise that lets you trust patchbay
  with a read-only account.** It doesn't depend on which software sits
  between. Device credentials are read-only accounts, and the lists of read
  commands enforce it.
- **Writing to the engines is what removes the hand edits.** Without it,
  the inventory stays in the engine, and the engine can't be replaced.
- **Managed is a fact about the stack, not a setting.** If a switch on a
  page made an engine managed, a mistake could let patchbay rewrite a
  LibreNMS that holds years of history.
- **A narrow, tested list beats a rule.** The pin shows the pattern: one
  setting, one test entry, and a mode that turns it off.

## Rejected

- **A write to engines that you run yourself, behind a setting.** An
  existing install gets adoption, which only reads, and a managed stack.
- **The Docker socket for rotation and setup.** The engines' own startup
  scripts and a request volume do the work with no root.
- **Credentials only in the engines.** The inventory then still lives in
  the engine, and a restore can't add devices again.

## Consequences

A stolen backup alone still reveals no credential, and a stolen data
directory does, as ADR-0005 says. The engine copies widen the places that
hold credentials, and the docs say so. Phase 5 replaces the config backup
copy with patchbay's own collector.
