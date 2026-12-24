# ADR-0008 — The plugin contract

*Status: accepted (2026-12-22), amended (2026-12-23, how you install a plugin: [#660](https://github.com/dsmorgan/patchbay/pull/660)) and (2026-12-24, plugins that read environment variables: [#717](https://github.com/dsmorgan/patchbay/issues/717)) · Issue: [#645](https://github.com/dsmorgan/patchbay/issues/645)*

## Context

A collector can ship as its own package, with no change to patchbay's core.
In practice, that covers only part of the job:

- Some core rules go by lists of built-in source names: which source wins a
  merge, which cable wins a port, how a VM's port gets its VLAN. A plugin
  can't join those lists.
- Some tables have no helper, so a plugin writes SQL to them and breaks when
  they change.
- A plugin reads its settings from the environment, with credentials in plain
  text.

The first plugins from outside this repository ran into the first two. After
1.0, plugin authors will expect the contract to stay put, so it has to be
right before then.

## Decision

A plugin can do what a built-in collector can, through a documented contract.
Built-in collectors use the same contract, so it gets real use.

### 1. A collector says what kind it is

`kind` is one of `monitoring`, `controller`, `firewall`, `hypervisor`,
`ipam`, `dhcp-dns`, `cable`, or `other`. Core rules go by kind, never by
name. patchbay stores the kind with the source, so a snapshot or a database
copy reads the same without the plugin.

A collector states its kind, not its rank. If each plugin picked its own
rank, two of them could both claim to be first.

### 2. Pass-throughs are part of the model

A powerline pair or a wireless bridge works as a cable that no switch can
see. A collector reports the two ports that are its ends. patchbay finds the
cabled end and places hosts at the other
([#642](https://github.com/dsmorgan/patchbay/issues/642)). The collector
never places those hosts itself, because the switch port that they appear on
belongs to another source.

### 3. The contract is the helpers, not the tables

Every table that a collector writes has a helper. Tables can change in any
release. Each helper that replaces rows takes `None` for "I couldn't read
it", which keeps the rows, and an empty list for "there are none", which
removes them. The config history helper redacts secrets itself, so a plugin
can't forget to.

### 4. Settings live in the database

A plugin declares its settings, and patchbay draws the form, encrypts the
secrets, and passes the values to `collect`. The rules of
[ADR-0005](0005-settings.md) apply as they do to a built-in source. Every plugin
declares its settings, if only to say that it has none. patchbay doesn't pass the env
file's variables to a plugin
([#717](https://github.com/dsmorgan/patchbay/issues/717)): a credential there is in
plain text, and patchbay can't mask what it doesn't know about.

### 5. The contract has a version

A plugin states the version it was written for. patchbay doesn't load one
that needs a newer version, or that is older than the oldest version it still takes, and
says so on **Settings**. Before 1.0 the
contract can change in a minor release, with a changelog entry. From 1.0,
minor releases only add to it, and a breaking change waits for the next
major release.

## Built in, or a plugin

A source is built in when many people use it and someone can test each
release on real gear. Everything else is a plugin. A plugin can move into
patchbay later, and its settings and rows carry over, because the contract is
the same. The sources that are built in today stay built in.

## A plugin is trusted code

A plugin runs inside patchbay, with everything patchbay can read, including
the other sources' credentials. The contract keeps a well-meant plugin from
breaking things. It doesn't contain a hostile one. So patchbay doesn't
install plugins from the UI. You choose the code yourself, in one of two ways,
and the docs say to install only code that you trust:

- Mount a read-only folder of wheels, which patchbay installs when it starts.
- Build an image of your own on top of patchbay's.

patchbay never downloads or builds a plugin when it starts, so a start doesn't
depend on the network. Nothing in its data directory decides which plugins are
installed. Wheels from the folder never replace the libraries that patchbay
ships. If the folder's plugins can't be installed, patchbay starts without them
and says why.

The read-only rule of [ADR-0007](0007-managed-engines.md) covers plugins too,
but patchbay can't enforce it for them.

## How we know that it's enough

The tests run an example controller, hypervisor, firewall, and address
manager, each written as a plugin against the documented contract, on made-up
data. If one of them needs a core change, the contract isn't done.

## Consequences

- The release candidate waits for this work. The upgrade floor stays at
  0.49.0 ([#441](https://github.com/dsmorgan/patchbay/issues/441)).
- Built-in collectors change underneath, and their results must not. The
  fixtures show that.
- A plugin without a kind works as `other`, until it declares one. One written for a
  version before 4 needs an update.
- Adding a kind later is a core change. We accept that, because a new kind
  needs new rules anyway.

## Not in 1.0

- Several entries of one kind ([#550](https://github.com/dsmorgan/patchbay/issues/550)).
- The type and quality of a link, such as wireless signal.
- Overlay networks in which every peer connects to every other.
- A plugin that runs in a process of its own.

## Rejected

- **Build in every source.** Each one needs gear to test on, and we don't
  have most of it.
- **Let a plugin set its rank, map color, and rules one by one.** Every core
  rule would become part of the contract, and none could change after 1.0.
- **Make the tables the contract.** Then no table could change after 1.0.
