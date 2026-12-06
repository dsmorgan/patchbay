# ADR-0006 — Upgrades and going back

*Status: proposed (2026-12-06)*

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

### From 1.0: one minor release at a time, in either direction

| Move | Example | Supported |
|---|---|---|
| Between patch releases of one minor | 1.4.0 ↔ 1.4.3 | yes |
| To the next minor | 1.4 → 1.5 | yes |
| Back to the previous minor, same database | 1.5 → 1.4 | yes |
| Across two or more minors, either way | 1.3 → 1.5 | one minor at a time |
| To the next major | last 1.x → 2.0 | yes, from the last minor only |
| Back across a major | 2.0 → 1.x | restore the backup |

Going back keeps your data and settings. The older release ignores what only
the newer one understands, and leaves it in place for when you upgrade again.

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
5. **CI tests both directions.** Each change runs against the previous
   minor's real code: upgrade its database, change something, go back, and
   upgrade again.

The same rules cover everything patchbay keeps beside the database, such as
the settings file and the key file from ADR-0005.

## Before 1.0 ships

- Rule 4 must be in 1.0.0 itself. A release can't refuse a newer database
  unless it already knows how to check.
- The CI test must run against the last 0.x release for the upgrade, and
  in both directions from 1.1.
- The example compose files use the `latest` tag, which can skip minors and
  cross a major. They must use a minor tag, such as `1.4`, which follows
  patch releases only.
- The upgrade section in `docs/deployment.md` must describe these moves.

## Consequences

- **Before 1.0, schema changes stay cheap**, and a backup before each
  upgrade matters.
- **After 1.0, a cleanup takes two releases**, and old columns stay a little
  longer.
- **If you fall several minors behind, you upgrade in steps.** Each step
  needs only one start of each service.

## Rejected

- **Reverse migrations.** Each one is code that runs rarely, on a database
  that already has a problem, and it deletes what the newer release added.
- **Going back any number of releases.** Nothing could ever be removed, and
  the number of paths to test would grow with every release.
- **Forward only after 1.0, too.** A bad release would leave you waiting for
  a fix, or losing every change since your backup.
