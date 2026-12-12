# ADR-0006 — Upgrades and going back

*Status: accepted (2026-12-06)*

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
- **A later release fixes a problem.** patchbay doesn't support running an
  older release on a database that a newer one has opened, even if it
  happens to work. Changes don't need code, tests, or docs for it.
- **The only way back is your backup**: the old image with the database you
  backed up before the upgrade. You lose what changed since.

### From 1.0: forward to any later minor, back one

| Move | Example | Supported |
|---|---|---|
| Between patch releases of one minor | 1.4.0 ↔ 1.4.3 | yes |
| To any later minor | 1.3 → 1.6 | yes |
| Back to the previous minor, same database | 1.6 → 1.5 | yes |
| Back two or more minors | 1.6 → 1.4 | restore the backup |
| To the next major | last 1.x → 2.0 | yes, from the last minor only |
| Back across a major | 2.0 → 1.x | restore the backup |

You can go back one minor even if the upgrade skipped some: after 1.3 → 1.6,
that's 1.5, not 1.3. Going back keeps your data and settings. The older
release ignores what only the newer one understands, and leaves it in place
for when you upgrade again.

## Rules from 1.0

1. **A patch release doesn't change the schema** or the meaning of stored
   data.
2. **A minor release only adds.** It doesn't remove, rename, or change the
   meaning of anything the previous minor reads.
3. **Removing something takes two minors.** The first stops using it and
   keeps it correct for the release before. The next one removes it.
4. **The database records which release last migrated it.** patchbay refuses
   to start on a database outside the moves in the table, changes nothing,
   and names the release to install instead.
5. **Every migration stays until the next major**, so an upgrade can skip
   minors.
6. **CI tests the supported moves.** Each change runs against the previous
   minor's real code: upgrade its database, change something, go back, and
   upgrade again. CI also upgrades a database from each earlier minor of the
   same major.

The same rules cover everything patchbay keeps beside the database, such as
the settings file and the key file from ADR-0005.

## Before 1.0 ships

- Rule 4 must be in 1.0.0 itself. A release can't refuse a newer database
  unless it already knows how to check.
- The CI test must run against the last 0.x release for the upgrade, and
  in both directions from 1.1.
- The example compose files use the `latest` tag, which can cross a major.
  They must use a major tag, such as `1`, which the image build publishes
  from 1.0.0. The 1.0.0 release switches the shipped files to it.
- The upgrade section in `docs/deployment.md` must describe these moves.

## Consequences

- **Before 1.0, schema changes stay cheap**, and a backup before each
  upgrade matters.
- **After 1.0, a cleanup takes two releases**, and old columns stay a little
  longer.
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
- **Forward only after 1.0, too.** A bad release would leave you waiting for
  a fix, or losing every change since your backup.
