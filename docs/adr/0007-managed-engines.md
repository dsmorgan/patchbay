# ADR-0007 — Managed engines, and what patchbay may write to

*Status: accepted (2026-12-12) · Issue: [#349](https://github.com/dsmorgan/patchbay/issues/349) · Plan: [install and lifecycle](https://github.com/dsmorgan/patchbay/blob/v0.52.0/docs/plan/install-lifecycle.md), decision 1*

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
| **Network devices** | Nothing, ever. patchbay's own code sends nothing to a device. The engines make the SNMP and SSH connections, and the docs tell you to give them read-only accounts. From phase 5, a collector runs only the read commands on a list for each platform. |
| **Managed engines**: the monitoring and config backup engines that the stack runs for patchbay | Create, change, and remove any device, credential, and setting there. |
| **External engines**: a LibreNMS or Oxidized that you run yourself | Read only. The one exception is today's pin of devices to their DNS addresses (`overwrite_ip`), and the rediscovery request. Both change a setting in LibreNMS, never a network device. |

patchbay writes its own database, key file, backups, and snapshots freely.

### What a managed engine allows

- **The monitoring engine, through its API:** add and remove devices,
  set their SNMP credentials, set the IP override, pause and resume a
  device's polling with the engine's own disable flag
  ([#552](https://github.com/dsmorgan/patchbay/issues/552)), rename a device,
  which keeps its id, graphs, and history
  ([#747](https://github.com/dsmorgan/patchbay/issues/747)), and queue a
  rediscovery. patchbay may change or remove any device in a managed engine, including
  one that someone added there by hand. It treats every device in the engine
  as its own and keeps no per-device marker, which is simpler and matches
  the managed engine's purpose.
- **The config backup engine, through the shared volume:** the device list
  and the engine's config. patchbay never overwrites a hand-written config file (the device list is
  patchbay's to write),
  and it never writes to the engine's git repository, which it only reads.
- **A request volume:** rotation requests, token acknowledgments, and the
  change of an SNMP credential's secret for the devices that use it, or of
  one device's credential
  ([#748](https://github.com/dsmorgan/patchbay/issues/748)), which
  the engine's script makes through LibreNMS's own models, so no container
  needs the engine's database password.
- **Setup by the image:** a managed engine's startup script may create its
  service account and token and set its discovery interval. On a moved
  install it adds beside existing accounts and removes nothing. Around the
  one `user:add` call it turns the engine's breach check of new passwords off
  and puts the earlier value back.
- **No Docker socket** for any container. The socket is root on the host.

### Managed or external

The stack decides, per engine, and you can't set it by accident. An engine is managed
only when it wrote its address and token into the private volume that the
stack file shares with patchbay. A source entry that you type is external,
however it is named. **Settings** shows managed engines by role, with no
credential to enter and nothing to delete, and shows external ones as
sources, as today. Where a saved entry points at the built-in engine through
its alias, **Ops** offers to switch it to managed. An Oxidized entry is the
exception ([#357](https://github.com/dsmorgan/patchbay/issues/357)): the
engine's web listener goes off when patchbay writes its config, so the entry
becomes the managed engine, and **Ops** says so. Device sections on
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
  login from a file that patchbay writes, readable only by the two
  containers that mount that volume. A kept copy of a hand-written config
  gets the same protection. A new SNMP secret for devices in use, or the
  secret of another credential for a device, passes
  through one request file in the request volume (mode 600), which the
  engine removes once it has changed the secret there or refused to
  ([#415](https://github.com/dsmorgan/patchbay/issues/415)); patchbay keeps
  it sealed in its database until the engine says done. Anyone who can read the engine's volumes or the data directory and key file can
  read the credentials.
- **A saved login password goes only where someone signed in sends it.** Device
  writes need sign-in, and `PATCHBAY_OPEN_SOURCE_EDITING` doesn't open them.
  An import of a settings file never sends a saved login password to another
  device or address, because the file can come from elsewhere: the device waits
  until its own form is saved. A login that newly goes to an internet address
  takes a yes for that address. Changing a credential never silently deletes
  engine history.
  *Amended 2026-12-24 ([#746](https://github.com/dsmorgan/patchbay/issues/746)):*
  until then, giving a login another device or a new name also meant entering
  its password again. That stopped only someone who was already signed in, and
  it made shared logins pointless. Now patchbay opens the saved password and
  encrypts it again for the devices that the login has.
- **Adoption only reads** from an external engine. The credential becomes a
  setting, and the original stays untouched.
- **They appear nowhere else:** not in a log, a page, an export, a snapshot,
  a support bundle, a backup without the key file, or an MCP answer. MCP
  stays read-only and has no tool that returns a credential.

### Keeping each write narrow

Each new write has one entry on the list that `tests/test_read_only.py`
checks, in the change that adds it. An API request not on the list fails
the test. For a file write, the issue that adds it names the module allowed
to write there, and the test checks it. The files that patchbay and the
engines share are part of the stack layout that 1.0.0 freezes
([ADR-0006](0006-upgrades.md#the-layout)): a minor only adds keys to them. A
write that you start in the UI needs a signed-in session and the existing
cross-origin check.

## Why

- **Writing to the engines is what removes the hand edits.** Without it,
  the inventory stays in the engine, and the engine can't be replaced.
- **Managed is a fact about the stack, not a setting.** A switch on a page
  could let patchbay rewrite a LibreNMS that holds years of history.

## Rejected

- **A write to engines that you run yourself, behind a setting.** Existing
  installs get read-only adoption.
- **The Docker socket for rotation and setup.** Startup scripts and a
  request volume do the work with no root.

## Consequences

A stolen `patchbay backup` file alone reveals no credential. A stolen data
directory does, scheduled backups included, as ADR-0005 says. The engine copies widen the places that
hold credentials, and the docs say so. A device added by hand in a managed
  engine can be changed or removed. Phase 5 replaces the config backup
copy with patchbay's own collector.
