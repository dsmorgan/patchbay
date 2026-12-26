# ADR-0005 — Settings live in the database and change in the UI

*Status: accepted (2026-12-06), amended (2026-12-12, 2026-12-16) · Issue: [#229](https://github.com/dsmorgan/patchbay/issues/229) · Amendments: [#333](https://github.com/dsmorgan/patchbay/issues/333), [#531](https://github.com/dsmorgan/patchbay/issues/531)*

## Context

App settings such as aliases and cables can come from the env file or from
**Ops**. The env file wins, so a setting in it is read-only in the UI. The
poller rereads the file every poll, but the web UI keeps the values it
started with, so the two can act on different settings. Editing in the UI
means editing long strings.

## Decision

The database owns every setting that describes your network or how patchbay
behaves, including each source's address and credentials. You change them in
the UI. A settings file fills the database once, on the first start.

The env file keeps only what patchbay needs to start and to decide who gets
in:

- the database, key, and snapshot paths
- sign-in, sessions, allowed hosts, and the override in rule 4
- HTTPS, and the default for verifying certificates
- the MCP token, and whether MCP may return config text

These stay out of the UI because a mistake there could lock you out, and an
open UI could rewrite its own gate.

## Rules

1. **The file never changes anything by itself after the first start.** The
   settings page shows how it differs from the database. You pick the entries
   to import. Removals start unselected, because removing a cable's entry
   removes the cable from the maps.
2. **An unreadable database is never an empty one.** patchbay seeds only when
   it can read the database and finds no settings there.
3. **Both services read the database**, so a change applies by the next poll
   with no restart.
4. **Editing a source requires sign-in, unless you opt out.** Without
   sign-in, anyone who can reach the UI can change what patchbay connects to.
   With `PATCHBAY_AUTH=none`, sources stay in the env file until you turn on
   sign-in or set `PATCHBAY_OPEN_SOURCE_EDITING=on`. If you later turn off
   whichever you used, polling continues and the sources become read-only.
   The override is off by default and lives in the env file, so nobody can
   turn it on from an open UI. While it opens editing to everyone, the
   settings page says so.
5. **A saved credential is never shown again**, only replaced. Changing a
   source's address, or turning off its certificate check, means entering the
   credential again, so nobody can send a saved one to a server of their own.
   The override doesn't change this rule.
6. **Credentials are encrypted** with a key in its own file beside the
   database, created on the first start. `patchbay backup` copies only the
   database, so a stolen backup doesn't reveal them. The key doesn't protect
   against someone who can read the data directory. Webhook URLs, which the
   database already holds, get the same treatment.
7. **Exports leave credentials out**, so you can share or commit the file.
8. **patchbay records each change**: when, who, and the old and new values.
   For a credential it records only that it changed. There is no undo button.

## The file is TOML

Each alias, cable, or capacity is its own entry, with an optional note:

```toml
[[cables]]
from = "core1:1/0/3"
to = "hyp1:vmnic6"
note = "Moved from 1/0/5 when the old card failed"
```

Python reads TOML without a new dependency. YAML would add one, and it can
read a bare `03:30` as a number and `on` as true. Comments in the file don't
survive an import and export, but notes do.

## File-managed installs use a command

Some people manage patchbay entirely from files, and today's rule serves
them. A mode that keeps the file in charge would bring back the read-only UI
and a second set of rules to test. Instead, `patchbay settings import`
applies the whole file, removals included, and takes source credentials from
the environment. A deploy script or a password rotation job runs it after it
updates the files. `patchbay settings export` writes the file.

## Upgrade

The first start imports the values in effect from the env file and **Ops**,
so the maps don't change. patchbay doesn't edit the env file. It logs which
lines no longer do anything, and the settings page lists them. Going back to
the earlier release brings back the settings from before the upgrade.

## Consequences

- **Breaking:** editing the env file no longer changes these settings. Anyone
  who automates that adds the import command.
- **The database is now the only copy of your settings** unless you export
  them, so backups matter more.
- **A restore needs the key file too.** Without it, you enter every
  credential and webhook URL again. Everything else still works.
- **Third-party collectors keep reading their own environment variables.**
  The collector contract doesn't change. Showing their settings in the UI is
  a later decision. *Superseded by [ADR-0008](0008-plugin-contract.md): a plugin
  declares its settings, and since
  [#717](https://github.com/dsmorgan/patchbay/issues/717) one that doesn't isn't
  loaded.*
- patchbay stays read-only toward the network. These settings change only
  patchbay.

## Build order

1. Storage, seeding, import, export, history, and the upgrade, for every
   setting except sources.
2. The settings page: rows you add, edit, and delete, with devices and ports
   picked from lists. It replaces the strings on **Ops**.
3. Sources: the key file, encrypted credentials, and **Test connection**.
4. Shortcuts where you notice the problem, such as "same device as…" on a
   device.

## Rejected

- **The file as a default that the UI overrides.** Every setting would still
  have two possible sources.
- **Credentials only in the env file.** Adding a source would still mean a
  file edit and a restart, and the split would have no simple rule.
- **Sign-in settings in the UI.** See the decision above.

## Amendment — 2026-12-12: the first password comes from a setup code (#333)

A new install from the stack file has no env file, so the decision above
leaves it nowhere to keep a first password. This amendment lets the database
hold the password and the MCP token, and it makes sign-in on for a new
install. The
[install and lifecycle plan](https://github.com/dsmorgan/patchbay/blob/v0.52.0/docs/plan/install-lifecycle.md#decisions) (decision
2) has the reasoning for the install. The rest of this ADR stands.

- **Sign-in is on for a new install.** The first start has no password, so
  patchbay is in setup mode until someone sets one.
- **The password hash can live in the database.** You set the first one in
  the browser, with a setup code that patchbay prints in the container log.
- **The env file still wins.** If it sets `PATCHBAY_AUTH`, the UI can't
  change the sign-in mode or the password. A password hash or MCP token in
  the env file likewise beats one in the database.
- **The UI can change the password for a signed-in session. It can never
  turn sign-in off.** Turning it off stays an edit to the env file.
- **The MCP token moves the same way.** You create it on **Settings**,
  patchbay shows it once, and the database stores only a hash. The gate in
  [ADR-0004](0004-mcp-server.md) then accepts the env token or the stored
  one, and the env token wins.
- **An install that already has a database keeps its sign-in mode,**
  including `none`. The new default applies only where no database exists.

The decision above gave two reasons to keep sign-in out of the UI. Both still
hold, and each has an answer:

- **Lockout.** `patchbay access`, run on the host, sets or resets the
  password. Anyone who can run it can already read the database, so it adds
  no new access. A locked-out owner doesn't need the env file.
- **An open UI rewriting its own gate.** Setup mode serves only the setup
  page, and that page needs the setup code, which only someone who can read
  the container log has. The code stays in the log until someone uses it.
  After setup, the UI changes the password only for a
  signed-in session, and it has no way to weaken the gate.

The env file keeps OIDC, sessions, allowed hosts, TLS and certificate
verification, the paths, whether MCP may return config text, and the override
in rule 4. Nothing about a first password needs them in the UI, and a mistake in
the sign-in ones could lock you out or open the gate.

In the Decision list, "sign-in" and "the MCP token" now mean the mode and
the override, not the two secrets. The "Sign-in settings in the UI" entry under Rejected no longer applies to
the password and the MCP token. It still applies to the sign-in mode, OIDC,
and everything else in the list above.

The endpoints, the code's format and lifetime, and the screens belong to the
implementation issues ([#335](https://github.com/dsmorgan/patchbay/issues/335),
[#340](https://github.com/dsmorgan/patchbay/issues/340)).

## Amendment — 2026-12-16: the sign-in lifetime (#531)

*Status: accepted (2026-12-16)*

The sign-in lifetime moves into the database too. **Settings** offers a
choice of six, from 12 hours to 1 year, and 30 days is the default.
`PATCHBAY_SESSION_HOURS` still wins when the env file sets it, and either
value is held to 1 hour through 365 days. **Sign out everywhere** stores a
session generation that every session's fingerprint includes, so it ends
every sign-in, the one that pressed it included. The rest of
this ADR and the first amendment stand.

The two reasons to keep sign-in out of the UI don't apply here:

- **Lockout.** The shortest lifetime is 1 hour. A shorter one can end your
  own sign-in, and you sign in again.
- **An open UI rewriting its own gate.** Only a signed-in session can change
  the lifetime or sign everyone out, and with sign-in off there is nothing to
  change. Neither action renews a sign-in, and a longer lifetime never
  lengthens one already issued, so a stolen cookie can't extend itself. A
  shorter one ends the older sign-ins at once, for good.

The mode, OIDC, the session secret, allowed hosts, and the rest of the list
above stay in the env file.
