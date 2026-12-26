# ADR-0006 — Upgrades and going back

*Status: accepted (2026-12-06), amended (2026-12-24: from 1.0, forward only;
see [the last amendment](#amendment-2026-12-24-forward-only-from-10-issue-714))*

## Context

Your settings now live in the database
([ADR-0005](0005-settings.md)), so a database that a release can't read
costs you more than a fresh poll. patchbay has no rule for which releases
can share a database. Each release migrates the database on its first start
and records no version in it, so an older release opens a newer database
without noticing.

Supporting every path between releases is too much work to test. Before 1.0,
the schema also changes too often for going back to be worth its cost.

## Decision

### Before 1.0: forward only

- **You can upgrade from any earlier release**, and you can skip releases.
  (From 0.51.0: from 0.49.0 or later. See the amendment of 2026-12-23.)
- **A later release fixes a problem.** patchbay doesn't support running an
  older release on a database that a newer one has opened, even if it
  happens to work. Changes don't need code, tests, or docs for it.
- **The only way back is your backup**: the old image with the database you
  backed up before the upgrade. You lose what changed since.

### From 1.0: forward to any later minor

| Move | Example | Supported |
|---|---|---|
| Between patch releases of one minor | 1.4.0 ↔ 1.4.3 | yes |
| To any later minor | 1.3 → 1.6 | yes |
| Back to an earlier minor, same database | 1.6 → 1.5 | no: restore the backup |
| To the next major | last 1.x → 2.0 | yes, from the last minor only |
| Back across a major | 2.0 → 1.x | restore the backup |

The way back is the backup that patchbay takes before each upgrade, restored
with `patchbay restore`. See the amendment of 2026-12-24.

## Rules from 1.0

1. **A patch release doesn't change the schema** or the meaning of stored
   data.
2. *Dropped (2026-12-24): a minor release only adds.*
3. *Dropped (2026-12-24): removing something takes two minors.*
4. **The database records which release last migrated it.** patchbay refuses
   to start on a database outside the moves in the table, changes nothing,
   and names the release to install instead, or the backup to restore.
5. **Every migration stays until the next major**, so an upgrade can skip
   minors.
6. **CI tests the upgrades.** Each change upgrades a database from each
   earlier minor of the same major.

The same rules cover everything patchbay keeps beside the database, such as
the settings file and the key file from ADR-0005. A minor doesn't change what
an earlier minor needs from the key file, because a restore doesn't bring back
an older one.

## Before 1.0 ships

- Rule 4 must be in 1.0.0 itself. A release can't refuse a newer database
  unless it already knows how to check.
- The CI test must upgrade a database from the floor, and from each earlier
  minor of the major from 1.1.
- The example compose files use the `latest` tag, which can cross a major.
  They must use a major tag, such as `1`, which the image build publishes
  from 1.0.0. The 1.0.0 release switches the shipped files to it.
- The upgrade section in `docs/deployment.md` must describe these moves.

## Consequences

- **Before 1.0, schema changes stay cheap**, and a backup before each
  upgrade matters.
- **After 1.0, a minor can rename or remove something in the database** in
  one release, with a migration.
- **Migration code and upgrade tests grow until the next major**, which can
  drop them.

## Rejected

- **Reverse migrations.** Each one is code that runs rarely, on a database
  that already has a problem, and it deletes what the newer release added.
- **Upgrading one minor at a time.** It would save some migration code and
  tests, but anyone who updates rarely would have to install each minor in
  turn.
- **Going back any number of releases.** Nothing could ever be removed, and
  the number of paths to test would grow with every release.

## Amendment (2026-12-12): the stack file and the engine images, issue #334

From phase 2, an install also keeps a stack file (`compose.yaml`, or
`compose.app.yaml` without the engines) and runs engine images that the
project publishes: `ghcr.io/dsmorgan/patchbay-monitor` and
`ghcr.io/dsmorgan/patchbay-config-backup`. 1.0 promises to keep that layout,
so the rules above cover it, as the closing paragraph of "Rules from 1.0"
says. This amendment states what that means. The revision that 1.0.0 ships freezes
(see the amendment of 2026-12-15 below), and the rules bind from there (see the
[plan](https://github.com/dsmorgan/patchbay/blob/v0.52.0/docs/plan/install-lifecycle.md#phase-2-one-stack-file-l)).

### The layout

The layout is what an install, or a script around it, can depend on:

- the service names `patchbay`, `poller`, `monitor`, `monitor-poller`,
  `monitor-db`, `monitor-cache`, and `config-backup`, and the network
  aliases `librenms` and `oxidized`
- the volume names
- the keys of the optional `.env` file: `PATCHBAY_VERSION`,
  `PATCHBAY_ENGINES`, `PATCHBAY_PORT`, `PATCHBAY_BIND`, `PATCHBAY_DATA`,
  `PATCHBAY_CONFIGS`, `PATCHBAY_SHARE`, and `TZ`
- the one published port, which belongs to `patchbay`
- the files in the `link`, `link-config-backup`, and `requests` volumes, through which the engines
  and patchbay pass addresses, tokens, and requests: their names and keys.
  Each carries a `format` number, which only a major changes; a minor only
  adds keys (#350, #353: the link file, the rotation requests and the
  poller's acknowledgment in `requests`, and the engine's rotation state
  files in `link`; their formats are in
  [the deployment guide](../deployment.md#what-the-engines-share-with-patchbay))
- the image names, and the tags that they share with patchbay, including the
  major tag from 1.0.0

The file carries a **stack revision**, which it passes to the image. The
revision changes only when the layout changes.

### Rules from 1.0

1. **A patch release doesn't change the stack revision.** It can change what
   an image contains, such as an engine's security update, but not the file.
2. **A minor release only adds to the revision.** It can add a service, a
   volume, or an `.env` key with a default. It doesn't remove, rename, or
   change the meaning of anything the previous minor uses.
3. **A release supports every stack revision of its major.** A minor only
   adds to the file (rule 2), so an older revision lacks newer services and
   nothing else. An operator who hasn't refreshed the file keeps a working
   install, and **Ops** says that the file is behind and shows the commands
   that refresh it. This matches "any later minor" in the table above.
4. **Removing a service takes two steps.** A minor first replaces its image
   with a placeholder that does nothing, behind the same name. The next major
   then removes the service from the stack file. The second step waits for a
   major because removing a service from the file is a revision change that a
   minor can't make (rule 2).
5. *Dropped (2026-12-24): the previous minor runs against the current
   minor's engines.*
6. **The engines' own database changes version only in a major.** The backup
   is the only way back, and restoring it runs an earlier release, whose
   engine must still open the monitoring database. So a minor can't move that
   database to a version that the earlier engine can't read. (The reason is as
   of 2026-12-24.)

### Why

- An install keeps the stack file and never edits it, so the file is as
  public a promise as the database schema. A change to a name or a volume
  breaks scripts and loses data, and an operator can't see it coming.
- The engines are part of the release: CI tests the stack as a unit, and one
  pull moves it.
- Phases 5 and 6 replace the engines with native collectors. The placeholder
  step lets that happen without an operator editing the file, and the major
  removes the leftover service on a schedule that you can plan for.
- Supporting every revision of a major lets an operator refresh the file
  after the upgrade, at any time within the major, instead of before it.

### Consequences

- **Phase 2 settles the revision that 1.0.0 ships**, so it must hold what phases 3
  and 4 need.
- **Engine database upgrades wait for a major**, which can make an engine's
  upstream version lag.

## Amendment (2026-12-13): the Podman unit bundle, issue #347

From phase 2b, a release also attaches `patchbay-quadlet.tar.gz`, the stack
as Podman Quadlet units, generated from the same template as the stack file.
A drop-in or a full copy of a unit depends on its names and keys, as an
override file depends on service names, so the bundle is part of the layout.

### The layout

- the unit file names: `patchbay.container`, `patchbay-poller`, `-init`,
  `-monitor`, `-monitor-poller`, `-monitor-db`, `-monitor-cache`, and
  `-config-backup`, each `.container`, with the container names and the
  `Wants=` and `PartOf=` links that make `patchbay.service` start, stop, and
  restart the stack
- the ten volume unit names (listed in the amendment of 2026-12-15), the network
  unit names `patchbay-default` and `patchbay-engines`, and the `VolumeName=`
  and `NetworkName=` they set. The bundle names its volumes
  `patchbay-<name>`, a set separate from Compose's, so an install uses one
  format or the other.
- the keys that an override can rely on: `Image=`, `PublishPort=`,
  `Volume=`, `Network=` with its aliases, `Environment=`, and
  `EnvironmentFile=` in `[Container]`, and `Requires=`, `Wants=`, `After=`,
  and `PartOf=` in `[Unit]` (`patchbay-init` before the monitoring database
  guards the password). The published port belongs to `patchbay`, and a
  different port needs an override, because `PATCHBAY_PORT` does nothing in
  the units.
- the env file, `%E/patchbay/.env` (`%E` is `~/.config` rootless and `/etc`
  rootful), which every unit reads whole. Of the stack file's eight keys,
  only `TZ` does anything in the units; the others are accepted and ignored.
- the minimum, Podman 4.9 (#344), with the netavark network backend that the
  bundle needs. Drop-ins work from 5.0. On 4.9 an
  override is a full copy of the unit in a directory that Quadlet reads
  first.

### Rules from 1.0

1. **The bundle carries the stack file's revision.** `PATCHBAY_STACK` is the
   same number, and the revision changes only when either layout changes,
   so rules 1 to 4 of the stack amendment cover the bundle: a patch release
   keeps it, a minor only adds units, volumes, or keys, and a removal takes
   two steps. "Keeps" means the layout above: the `Image=` tag and the
   release in the header change with every release, so the file isn't
   byte-identical.
2. **Rule 3 applies unchanged.** A release supports every revision of its
   major, so an operator who keeps an older bundle or an override keeps a
   working install, and the migration guide says how to refresh the bundle. **Ops** flags a bundle
   whose `PATCHBAY_STACK` revision is behind the running release, as it does
   for the stack file, with the Podman refresh steps (#348). A full copy of a unit
   on 4.9 is the operator's to refresh: it keeps its old `Image=` and keys.
3. **The minimum Podman version rises only in a major**, as the engine
   database does (rule 6 of the stack amendment). A minor can use only what
   4.9 reads.
4. **What isn't listed isn't promised.** The unit's other keys, such as
   health checks and `PodmanArgs=`, can change in any release, because they
   implement the layout and aren't part of it.

### Why

- A bundle that renames a unit or a volume strands an override and, for a
  volume, loses data, as a stack file would.
- One revision for both formats means one set of rules and one CI check
  (#345) that the formats agree.
- Raising the minimum on a minor would leave a host that can't upgrade
  without replacing Podman.

## Amendment (2026-12-15): what freezes, issues #505 and #506

The revision that the 1.0.0 stack file ships freezes, not revision 1 or 2.
The 1.0.0 commit raises `stack.REVISION` (to 3 if nothing else raises it
first), so **Ops** reports an older kept file as behind and shows the refresh
command.

The layout also includes:

- the ten volumes: `data`, `share`, `requests`, `requests-config-backup`,
  `link`, `link-config-backup`, `configs`, `engine-secrets`, `dbdata`, and
  `lnms_data` (each also a `patchbay-<name>` unit on Podman)
- one more `.env` key, beyond the list above: `MYSQL_PASSWORD` (`init.env` on
  Podman), which `init` adopts into `engine-secrets` (#441)

`lnms_data` keeps its underscore. A rename would move every install's
LibreNMS data to a new volume.

## Amendment (2026-12-23): upgrades start from 0.49.0, issue #441

From 0.51.0, patchbay upgrades only a database that 0.49.0 or later has run on
(`release.FLOOR`). It refuses an older one before it changes anything, and says
to run 0.49.x first and let it poll once.

- **No record on a database that holds data means too old.** Releases before
  0.35.0 wrote none. An empty database still starts.
- **A damaged record locks nobody out.** patchbay treats the database as one of
  its own release, takes the pre-upgrade backup first if it can, and warns in
  the log and on **Ops**.
- **A database that lacks columns is refused** (from 0.52.0, which can't add the
  older ones), whatever it records. The way back is a backup.
- **A restore follows the same rule**, by command or on the setup page, and
  leaves the current data as it was.
- **From the floor on, rule 5 holds:** each migration stays until the next major.

Why: 1.0 would otherwise carry, and have to test, every conversion since the
first release. The cost is one extra step, once, for an install that is far
behind. This doesn't reopen "one minor at a time", rejected above: from 0.49.0
on, you can skip releases.

## Amendment (2026-12-24): forward only from 1.0, issue #714

**Decision.** From 1.0, patchbay moves forward only between minors: to any
later minor of the major, and to the next major from the last minor. It
refuses a database that a later minor opened, before it changes anything. To
go back, install the earlier release and restore the backup from before the
upgrade with `patchbay restore`; the refusal gives the commands and names the
backup. Patch releases of one minor
still move both ways, because a patch changes no schema. A stack file that you
kept from an earlier revision of the major still works (rule 3 of the stack
amendment).

**Reason.** An older release resets or drops some of what a newer one added,
and can't know that it did. Every later release would have to be built and
tested around that. The backup and the restore command exist and are tested
today.

**What it costs.**

- You lose what changed since the upgrade: settings, alert history, and
  everything else in the database that a poll can't rebuild.
- You go back to the release that you came from. After 1.3 → 1.6, that's 1.3.
- After a patch upgrade, `--pre-upgrade` restores the state from before the
  patch, which an earlier minor still refuses, so you restore the backup from
  before the minor upgrade by its name. patchbay keeps the last three pre-upgrade
  backups, and also the newest one from before a minor upgrade, however many
  patch releases follow (#715).
- The engines' data isn't in the backup, so it stays as the newer release left
  it. Rule 6 of the stack amendment keeps the monitoring database at a version
  that the earlier engine reads. patchbay doesn't promise that an earlier release works with newer engines. CI still
  runs the restore steps on Podman after an upgrade from the previous release
  (#504).

**The floor.** It stays 0.49.0 for 0.90.0 and all of 1.x.
