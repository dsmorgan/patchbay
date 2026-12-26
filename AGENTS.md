# AGENTS.md — patchbay

Working notes for AI-assisted development, in the cross-tool `AGENTS.md`
convention. Read `docs/architecture.md` (spec + roadmap) and
`docs/pluggability.md` (component model) first. The rest of `docs/`:
`collectors.md` (the collector contract), `configuration.md` (every
variable), `deployment.md` (compose stack, upgrades, backups), `stack-internals.md` (what the stack does inside), `podman.md` (the Podman units),
`plan/install-lifecycle.md` (the install and lifecycle plan, #311), and `adr/`
(decisions: 0001 page shell, 0002 routed view, 0003 alerting, 0004 MCP,
0005 settings, 0006 upgrades, 0007 managed engines).

Personal notes belong in `CLAUDE.md` or `CLAUDE.local.md`, both gitignored,
never here.

## The two-repo split (absolute rule)

This repo is public and site-agnostic. Everything describing the real network —
hostnames, IPs, credentials, configs, DB files, fixtures — lives in the private
site repo at `../patchbay-site` (never committed here). `.env.example` lists the
common knobs and docs/configuration.md documents every one; the real `.env` is in
patchbay-site. Before committing, check nothing site-specific leaked into code,
tests, or docs: fixtures use invented names, RFC 5737/3849 addresses, and
locally administered MACs (`02:...`), as `demo.py` does.

## Dev workflow

- Editable install in `.venv` from `uv.lock`; `uv sync --locked --all-extras`. After editing
  dependencies in `pyproject.toml`, run `uv lock` and commit `uv.lock`: the image builds
  with `--locked` and refuses a stale lock
  (uv, not pip — the venv may not have pip bootstrapped).
- Run the live instance:
  `PATCHBAY_ENV=../patchbay-site/.env PATCHBAY_DB=../patchbay-site/data/patchbay.db .venv/bin/patchbay web --host 127.0.0.1 --port 8080`
  (from a worktree, see the worktree note below).
- Polling: `patchbay poll` runs one cycle (`--source NAME`, repeatable, limits
  it to those collectors);
  `patchbay poller` repeats it every poll interval (a setting, default 300 s)
  and stops cleanly on SIGTERM. The stack file's `poller` service runs
  `patchbay poller`; nothing on a dev machine polls unless you run it.
- Demo data, no site needed: `patchbay demo` writes `./demo.db` (`--db PATH`
  for elsewhere). It ignores `PATCHBAY_DB`, so set that for the commands
  that read it: `PATCHBAY_DB=demo.db patchbay web` (likewise `snapshot` and
  `mcp`). `scripts/demo.py` runs the demo in a container on port 8113: the
  published image by default, this checkout with `--build`.
- Templates hot-reload; **Python changes need a server restart**. dotenv only fills
  *missing* env vars, so changed `.env` values also need a process cycle. Settings
  in the database don't, nor do built-in sources in the env file, which every
  `load_settings()` reads afresh.
- Quick verification without the server: FastAPI `TestClient` against the
  demo DB (`patchbay demo --db <path>`) or a copy made with `patchbay backup`,
  never the live file: handlers run `db.init`, which migrates on connect.
- `pytest` (after `uv sync --locked --all-extras`; the web extra carries
  FastAPI and the MCP SDK): 8828 tests, no network, hermetic env via the
  `clean_env` fixture. Every normalizer bug family has a regression test —
  add one when fixing anything there. The `scrub_config`, `redact_xml`, and
  `hide_userinfo` linearity tests time each call against the same call on a
  quarter of the input (the `assert_linear` fixture); heavy load can still
  fail one, so rerun it alone.
  A test still running after 120 s dumps every thread's stack
  (`faulthandler_timeout` in `pyproject.toml`); read the dump to find a hang.
  One still running after 240 s (`TEST_LIMIT_S` in `tests/conftest.py`) dumps
  the stacks again and stops the run (no junit or coverage file is written), so a hang ends the job in minutes.
  CI runs `pytest -q -n auto --max-worker-restart=0 --durations=15` (pytest-xdist, in the `dev` extra) and
  stops the job at 15 minutes; add `-n auto` locally to cut a full run from about
  10 minutes to 3.
  New tests must be safe in parallel: no fixed ports, no shared paths outside `tmp_path`.
  `tests/test_docs_links.py` checks links into the docs: give a new link from
  the app to them an entry in its `REQUIRED` list, and never remove one.
- **In a git worktree, test the worktree's code explicitly.** A worktree has
  no `.venv` of its own, and the main checkout's editable install points at the main
  checkout's `src/`, so plain `pytest` silently tests the wrong code. Run
  `PYTHONPATH=$PWD/src <main checkout>/.venv/bin/python -m pytest -q`, and the
  same `PYTHONPATH` with `-m patchbay` for the CLI. Run scripts with that
  interpreter too (`<main checkout>/.venv/bin/python scripts/screenshots.py`).
  Never add `-I`: isolated mode ignores `PYTHONPATH` and imports the main
  checkout again. Put worktrees
  beside the repo (`../patchbay-wt-<topic>`), never inside it.
- Every change, the owner's and a release included, lands on `main` by pull
  request: the `required checks` ruleset needs `pytest` and `upgrade`
  (`test.yml`; `pytest` runs on Python 3.13 from `uv.lock`), `build`
  (`container.yml`), and `stack-test` (`stack-test.yml`), and nobody
  bypasses it. `test.yml`'s `stack` job (the stack files and the unit
  bundle) runs too, unrequired. Small, single-topic commits. A user-facing change adds a
  `CHANGELOG.md` entry under `## [Unreleased]` ending in its issue number,
  `(#N)`; contributor-only docs such as this file don't. A change that asks
  the operator to do or decide something also adds a `[[note]]` to
  `src/patchbay/upgrade_notes.toml` with the coming release and a matching
  **Upgrade notes** bullet (release step 6).

## Code map

A poll (`poll.run_cycle`, which both `cli.cmd_poll` and the /ops Poll
button call) runs each configured collector and then `normalize()`,
committing each source on its own; a closing normalize pass, the alert
engine, and the poll record follow. Notifications and snapshots go out
after the commit (`poll.deliver`). Change the cycle there, never in a
caller. Pages write only on a POST (/settings, /ops, /alerts, map
positions, deleting a snapshot or stored config history, **Back up now**, sign-in, and
/setup); the MCP tools and `/healthz` open the database read-only.
Every `mode=ro` open goes through `readonly.py` (#663): after a kill in the
middle of a write, it lets SQLite undo that write first, or no read-only
connection could read again. Never delete a `-journal` file.

- `collectors/` — one module per source (librenms, opnsense, pfsense, unifi,
  vsphere, phpipam, oxidized), writing raw observations through `db.py`'s
  upserts. docs/collectors.md is the contract.
- `source_kinds.py` — what kind of source each one is (#641, ADR-0008): from
  the collector, stored in `source_kinds` by the poll. `link_sources.py` — the
  link tiers, map labels, and colors, worked out from the kinds. Core never
  compares a source with a collector's name: go by the kind, or add the place
  and the reason to `ALLOWED` in `tests/test_plugin_contract.py`.
- `normalize.py` — one real device = one record: merges duplicates, fuses
  half-links, applies declarations, places endpoints, infers unmanaged
  switches, and expires stale evidence.
- `chosen_roles.py` — the role someone chose for a device (#697), laid over
  `devices.role` by each normalize and each save. A collector's writes and the merge see
  the role that patchbay worked out (`db.uncover_roles`), so a new helper that writes or
  reads a role during a collection calls that first.
- `db.py` — schema and migrations (`db.init`), upserts, boot times and
  reboots (`record_boot`, #468), the poll lease, `app_state`. `config.py` — `load_settings()`: the `Settings` that collectors
  and the normalizer read, from env vars and the stored settings.
- `settings_store.py` — the settings the database owns (ADR-0005): their
  table (`SETTINGS`), the first start's seeding, the TOML file, and history.
  `settings_view.py` — the /settings page: each setting's words and inputs
  (`TABLES`, `SINGLES`), and its edits, which `change` runs. `settings_nav.py` —
  its sections (#447), each at `/settings/<slug>` from the same context and
  partials: which anchors, tables, and value blocks each one shows, `url()`
  for a link to an anchor (templates: `settings_url`; never write
  `/settings#x`), the search index, and each section's state for the
  overview's cards and the problem count in each section's link badge (#541),
  from the page's own context. `/settings/export/settings.toml` downloads the file
  that the Settings file page previews: same `to_toml`, same sign-in gate. `shortcuts.py` —
  the links to it from the device page, the maps, and /alerts: offer one only
  where the setting changes that page. Anyone can craft such a link, so it
  fills only the inputs in `settings_view.LINKED`, never a source's, and a
  snapshot has none.
- `sources.py` — the built-in data sources: each one's fields and variables, who
  may edit them, and what may not move without the credential. `source_view.py` —
  their part of /settings. `source_check.py` — **Test connection**. `vault.py` —
  the key file, and encryption of credentials and webhook URLs.
- `config_backup.py` and `config_repo.py` — the managed config backup
  engine's files: the one writes its config and device list (#356), the other
  reads its history (#357). `host_keys.py` reads the SSH host keys that the
  engine records (images/config-backup/hostkeys.rb) and asks it to forget one
  through the engine's own `requests-config-backup` volume (#425); patchbay
  never contacts a device.
- `scheduled_backup.py` — the poller's daily database backup, and **Back up now** on
  Ops and setup's last screen (#698): both through `db.backup`, each kind with its own
  name and retention, so neither removes the other's. `holds` says whether a backup has
  the latest settings, devices, and password: setup offers no other one.
- `backup_state.py` — how each device's config backups stand, in words, for every
  page and the poll (#682): the one place that maps the engine's errors, by class, never
  by their text. The engine tries a changed line again by itself (`listing` in
  images/config-backup/hostkeys.rb): never from how a run went, or a refused login would loop.
- `devices.py` — the managed monitoring engine's device list (#354, ADR-0007;
  **Edit** saves through `/settings/devices/edit` in `web.py`, credential first, #748):
  the add and the removal from **Settings**, which take a signed-in session,
  and the poll's restore step (`poll._restore`), which adds again each device
  that the engine lacks. Only those import it (`tests/test_read_only.py`).
  The devices and their SNMP credentials are settings (`DEVICE_SETTINGS`):
  only `change_devices` and the command line's import change them, and the
  secrets are sealed in `snmp_secrets`, never in an entry.
- `device_rename.py` — a device's new name (#747): `devices.rename` holds the poll lease,
  has the engine rename it, and `save` moves everything patchbay stores by name in one
  transaction. A new table or `app_state` key that is keyed by a device's record name goes in
  `normalize._rename_refs` or `_move_record`; one keyed by its hostname goes in `_move_state`.
  `begin` notes the rename first, and the restore step ends one that stopped halfway, by the
  engine's device id. While it is open, no other device can take its new name
  (`claimed`, from `settings_store._change`). A setting with one entry for each device or port
  goes in `ONE_FOR` too. The engine gets the device's address as its IP override before the new
  name (`devices._hold_address`), because LibreNMS polls a device without one at its hostname.
  The `was` field of a device keeps its earlier names: config history of
  those is the device's (`config_repo.RepoReader.former`), so no other device may take one.
- `device_form.py` — what **Add a device**'s form means (#673): `settle` is the one gate
  to the engine, by the table in its docstring. A page that asks a question carries no
  marker, so nothing is sent until someone answers. Add no other path past it, and change the
  table and the random walk in `tests/test_device_form.py` with it.
  LibreNMS takes an SNMP error as an answer, and fills in the hostname (`devices.gave_nothing`,
  #695): the add's answer, setup, Settings > Devices, and Overview's other devices say that such a
  device gave no details. Its status is still up everywhere, and no alert says it.
- `name_lookup.py` — DNS lookups that a page asks for (#673): **Add a device**'s
  **Look up** and the neighbors list. Bounded threads and time, a short cache, and
  the addresses that are never offered. The socket calls are in `dns_fallback.py`.
  Tests get no answers (`conftest.py`) unless they patch `_resolve`/`_reverse`.
- `snmp_rotation.py` — a new secret for an SNMP credential that devices use
  (#415): the request (through `rotation.write_snmp`, the one request file
  with a secret), the wait for the engine's state file, and the save, only
  after the engine says done for the nonce that patchbay waits for
  (`settings_store.save_rotated_snmp`). Another credential for one device
  (#748, `ask_device`) takes the same path, one change at a time across both:
  the request says `assign` in place of `snmp`, which an older engine refuses. The engine's side is
  `images/monitor/setup.sh` (`rotate-snmp`) and `rotate-snmp.php`.
- `adopt.py` — adoption (#359): the devices that the monitoring engine has
  and patchbay's list doesn't, from the stored LibreNMS list and a fresh read
  of it (one GET, for the SNMP credentials). It plans and checks; the Settings
  route saves through `change_devices`. It never imports `devices.py` and
  writes nothing to an engine. Nothing reads a hand-written `router.db` or
  Oxidized config (#470): the switch to patchbay's files
  (`/settings/logins/switch`, a signed-in review and confirm) calls
  `config_backup.ask_keep`, so the next write (or a poll's, if that one
  fails) keeps a copy of each hand-written file beside patchbay's, by its
  bytes alone.
- `wizard.py` — the setup wizard (#358): which installs get it (a marker
  that only premigrate's first start of a new stack install writes, and a
  restore removes), and how far it got, in `app_state`. Its screens
  (`templates/wizard.html`) are parts of Settings, drawn from
  `_read_settings_page` and the shared partials (`_settings_sources.html`,
  `_device_add_form.html`, ...), and their forms post to the Settings
  routes with `next`, which `wizard.safe_return` allows only for a wizard
  screen. Never add a save path of its own. What runs the network (#687) decides which
  screens there are (`ORDERS`), and no answer means switches. The controller screen's form
  posts to `/settings/source/controller`, a plain form over the same save and test as
  `/settings/source`.
- `attention.py` — the check rules. `alerting.py`, `transports.py`,
  `silences.py`, `expected_tunnels.py`, `known_cables.py` — the alert engine
  around them (ADR-0003).
- `web.py` — the FastAPI app: routes, nav, the `/graph` proxy, `/healthz`,
  and the `/mcp` mount. Most pages build their data in framework-free
  modules (`device_view.py`, `alert_view.py`, `config_view.py`, `find.py`,
  `routed.py`, `spare_ports.py`, which the snapshot and the MCP
  `spare_ports` tool share with the device page); the topology graph's `build_topology_graph` lives in `web.py`
  itself, and the snapshot and the MCP `links` tool import it from there.
  `addresses.py` lists every address of a guest or endpoint (#579) for the
  pages, the snapshot, and MCP, from `nic_addresses`, which only it reads
  (`tests/test_addresses.py` checks), plus the sightings and endpoints.
- `mcp_server.py` — the read-only MCP tools (ADR-0004), on those same builders.
- The stack file's lifecycle: `managed.py` (which engines the stack runs, from
  the `link` volumes), `stack.py` (the stack file and its `REVISION`),
  `stack_health.py` (Ops' engine cards and the support bundle),
  `premigrate.py` and `release.py` (the pre-upgrade backup and the recorded
  release, ADR-0006), `access.py` (setup mode and the password in the
  database), and `upgrade_notes.py` (the notes in `upgrade_notes.toml`).
- `snapshot.py` (break-glass HTML, `scrub_config`), `retention.py` (tiered
  keep), `redact.py` (secret redaction for config history, snapshots, and
  the UI), `config_document.py` (the stored form of a config that a plugin
  hands to `db.save_config`), `auth.py`, `demo.py`, `ports.py` (`port_kind`).

## Architecture invariants

- **Read-only, permanently**: nothing patchbay runs may change a network
  device. The boundary for writes to engines that the stack runs for
  patchbay is [ADR-0007](docs/adr/0007-managed-engines.md) ; each new write
  needs its entry on the `tests/test_read_only.py` list. Collectors and the pages that fetch from sources (the `/graph`
  proxy, `/configs`) send reads only; UniFi's session login is the one
  POST, and OPNsense's `search*` endpoints are read with GET even though
  they accept POST. The one action patchbay asks of a source is
  `/ops/rediscover`, which queues a LibreNMS rediscovery: LibreNMS then
  reads the devices again, and nothing on them changes. In the same way,
  pinning (`pin_ips.py`, #304, #307, #309) sets one LibreNMS device
  setting, `overwrite_ip`, to the device's DNS address, so LibreNMS
  monitors by address; no network device changes. Only the poll's pin step
  (`poll._pin`, called only while the mode `librenms_pin_ips` is `once` or
  `follow`, from the poller or the /ops Poll button), the two /ops pin
  requests (`web.ops_pins_plan`, `web.ops_pins_sync`, each refused while
  the mode is `off`), and `patchbay pin-ips` import `pin_ips.py`, never a
  collector, another page, or the MCP server, and they send it with the
  LibreNMS token patchbay polls with. `pins.py` holds the words, the saved
  state, ownership (`librenms_pins`), and Don't pin, and sends nothing.
  `tests/test_read_only.py` enforces the rule: each collector's requests,
  answered or refused, must be GETs to paths on its list; every call of a
  write verb, every import of a raw network or process module (`socket`,
  `subprocess`, `urllib.request`, ...) in `src/patchbay` must be on a list
  with its reason; no `getattr` may compute its name; and the vSphere
  collector may call only read methods. Only `cli.py`, `poll.py`, and
  `web.py` import `pin_ips.py`, each inside the functions listed there.
  Adding an endpoint means adding it there, in the same change.
- **DNS fallback** (`dns_fallback.py`, #307): `patchbay poll`, `web`, and
  `pin-ips` wrap `socket.getaddrinfo`. It acts only inside a source's own
  connection (`dns_fallback.Scope`, entered by limits' clients while they
  connect and around vSphere's fetch), for that source's hostname with a
  dot, and only on `socket.gaierror`: it serves the address that name last
  resolved to (saved in `app_state` after each poll), else, only for an
  HTTPS request with the certificate checked on the source's own port,
  IPAM's one address under exactly that name. Clients keep the hostname for
  TLS and `Host`. Webhooks, sign-in, the Settings Test connection, and every
  other lookup get DNS alone, and pin_ips's own lookups bypass it
  (`dns_fallback.lookup`), or a remembered or IPAM address would pass for
  DNS's answer and become a pin.
- **Collectors are plugins** (`src/patchbay/collectors/`, registered via `register()`;
  third-party ones via the `patchbay.collectors` entry-point group —
  docs/collectors.md is the contract). They write raw observations; they never
  resolve conflicts — that's `normalize.py`'s job. `collect()` runs in a
  caller-managed transaction: raise on failure, never `conn.commit()`, and
  make every network call before the first write — the write lock lasts
  from there to the commit, and the UI waits on it (#109).
- **Nothing blocking on the event loop**: a route that touches SQLite is a
  plain `def` (FastAPI runs it in the threadpool); one that must stay async
  reads its body in an async dependency or offloads with `run_in_threadpool`.
  A GET doesn't write (db.init's one-time migrations aside). One poll at a time across processes: the `poll_lease`
  row in `app_state` (`db.claim_poll_lease`), not an in-process lock.
- **Upgrades come from 0.49.0 or later** (`release.FLOOR`, #441, ADR-0006's
  amendment), and can skip releases. An older database, or one with data and no
  release record, is refused before anything changes: by `premigrate.prepare`
  at each start and command, by both restores, by the MCP tools, and last by
  `db.init` itself (`release.TooOld`). So add no migration, shim, or check for
  a database from before 0.49.0, and keep each one that a later release needs.
  A new column goes into `db.SCHEMA`, a migration, and `db.ADDED_SINCE_FLOOR`:
  a database, or a backup, that lacks a column not listed there is refused as
  damaged (`db.missing_columns`).
  A test that needs an older database gives it a record from the floor on
  (`db.set_state(conn, release.STATE_KEY, "0.49.0")`), and deletes the
  record only to test the refusal. What `db.init` stores before the record goes in
  `release.BEFORE_RECORD`. A new command that opens the database calls
  `cli._prepare_database` first.
- **Only a start or a command creates the database** (#716): `premigrate.prepare`, which
  each calls first, and `demo` for its own file. After it, `db.connect` and `db.open_existing` raise `db.Missing` for a missing
  or empty file. Never call `sqlite3.connect` on the database's path yourself.
- **From 1.0, moves go forward** (ADR-0006's amendment of 2026-12-24, #714): a
  database that a later minor opened is refused, and the way back is
  `patchbay restore` of the backup that the refusal names (`premigrate.openable`;
  not `--pre-upgrade`, which after patch upgrades is refused again). Only patch releases of one minor move both
  ways, so a patch changes no schema. A minor can change or remove what an
  earlier one reads, with a migration, but not the engines' database version,
  which changes only in a major. A kept older stack file still works.
- **Evidence ages out**: non-declared links and inferred switches expire after
  `EVIDENCE_TTL` (2h; `HINT_TTL` gives a hypervisor's intermittent hints
  24h) without a refresh, except a link touching a down or notresponding
  device, whose silence explains it (`normalize._outlived`); live evidence is re-upserted every
  poll/normalize. Declared rows live and die by the stored declaration only.
  The link-down rule remembers stated cables past the TTL in `known_cables`
  (#79), so a pulled cable keeps alerting without the map drawing it; that
  table is the alert's memory, never the map's.
- **Identity vs liveness**: names, MACs, and addresses are stable facts worth
  recording even from a stale/disconnected source (vCenter caches a
  notResponding host's config); speed and oper-status are liveness and must be
  omitted rather than written stale — omitted means "no opinion" in
  `upsert_interface`, so the last good value stands.
- **No cable ends on a kernel port**: `port_kind` returns `kernel` for vmk*/
  vswif*/VM adapters. Their MACs identify *which host* a switch port leads to
  (that's how a hypervisor uplink is found when CDP/LLDP is silent), but the
  physical end is the pnic, so such link ends are demoted to `?`. When several
  interfaces share a MAC, the physical one wins.
- **Auth is a gate, not an identity system** (`auth.py`): `PATCHBAY_AUTH` is
  none, password, or oidc; HMAC-signed cookie, secret persisted in
  `app_state`. `auth.gate` checks in order: a host off `PATCHBAY_ALLOWED_HOSTS`
  gets 400 (the MCP SDK's DNS-rebinding check uses the same list); a
  cross-origin request with any method but GET, HEAD, or OPTIONS gets 403 in
  every mode, `/mcp` included even with a valid token; a new stack install
  with no password yet is in setup mode (`access.py`), which serves only
  `/setup`, its restore, `/healthz`, and static files; then `/mcp` gets its
  own gate (`auth.mcp_gate`), a bearer token: `PATCHBAY_MCP_TOKEN`, or else
  the one made on **Settings**, kept as a hash (`mcp_token.py`); 404 while
  neither is set, 401 for a missing or wrong token. The cookie never opens
  `/mcp` and the token opens nothing else. `/healthz` needs no sign-in and
  says only ok or stale. A session carries its issue time, and
  `authenticated_identity` checks its age against the lifetime in force
  (`PATCHBAY_SESSION_HOURS`, else the value chosen on **Settings** in
  `app_state`, else 30 days; #531), never `exp` alone. **Sign out
  everywhere** replaces `app_state`'s session generation, which the
  fingerprint includes once it exists.
- **The database owns the settings** (`settings_store.py`, ADR-0005): every
  variable in `settings_store.VARS` counts only on the first start, which
  `ensure` runs once under the write lock. Every later write goes through
  `change`, which records history. An entry has no id of its own: the page
  names one by its key and content (`settings_view.row_ids`), so a save on an
  entry that changed since is refused, never merged. Settings, or a first start's settings file,
  that can't be read are never empty: no poll, seeding, or import runs on
  them. Read-only callers (`/healthz`, the MCP server) use `effective`, never
  `ensure`. patchbay never writes the env file, and sign-in, HTTPS, and paths
  stay in it. **No new environment variables**: a new setting is an entry
  in `settings_store.SETTINGS` with no variable (`Value.var` empty); the env
  file keeps only what ADR-0005 lists.
- **A source has one owner** (ADR-0005 rule 4): the env file, until the first
  start, poll, or settings change with sign-in or `PATCHBAY_OPEN_SOURCE_EDITING` on moves every
  built-in source into the database (`settings_store._take_over`), for good.
  It waits while a source in use can't move (`why_not_moved`): each service notes what its own
  environment has at every start and poll (`note_env_sources`, #672), so pass `ensure` the
  service whose environment it is, and never let one write another's row. An env file without
  sources is taken over only when someone adds or imports one.
  A stored doc has a `sources` key only then. Afterward `sources.editable`
  decides only whether the UI may edit them, and the server checks it on
  every route.
- **A saved credential goes only where it was saved for** (ADR-0005 rule 5):
  `settings_store.merge_credentials` enforces this for every way to change a
  source, and **Test connection** goes through it too. The ciphertext names its
  address and certificate check. Never put a credential, a mask, or a hash of one in a page, an id, history, an
  export, a log, or an error (`sources.hide`, which hides only the credential of the source
  that the text came from: more would confirm guesses). A credential that can't be decrypted
  isn't empty, and its source isn't gone: it stays configured, and its poll fails
  without a request (`collectors.Unusable`). Pass `settings.verify_for(name)` to
  every client, and never follow redirects. **Test connection** runs in its own process
  (`source_check.run`), because only killing it bounds what a hostile server can do.
- **A plugin's declared settings** (#644, ADR-0008) are in the `plugins` setting, and its
  credential is in `source_credentials`, under the same rules and by the same code.
  `plugin_settings.py` has the fields. Every setting that isn't a secret counts as its
  address (`sources.place`). Read a value only as what the plugin declares *now*
  (`plugin_settings.resolve`): a secret from the credential, the rest from the entry. A text that
  became a secret is dropped on every read (`settings_store.without_secrets`) until `_settle`
  encrypts it. Nothing shows the plugin's own text without escaping, or its exceptions' at all.
- **Config backup logins** (#356, ADR-0007): a login's password is in
  `login_secrets`, encrypted for the devices and addresses it was saved for
  (`settings_store.login_targets`); taking a device away narrows it. A form that gives
  a login a device, or a new name, encrypts it again without asking (#746, `Typed.gives`
  and `saved_as`). An import never does, and a device that waits gets it only from its own
  form (`seen`, the address that the form showed) or with a new password. `config_backup.py` is the one module
  that writes the managed engine's folder (`/run/patchbay/configs`), only
  for a managed, polled engine, and only over files that start with its mark;
  `login_view.py` is the Settings section. A password that newly goes to an internet
  address takes a yes for it (#673): save logins from the web only through
  `web._confirmed_public`, and decide where a password goes only in
  `settings_store.login_goes`. The engine image's watcher
  (`images/config-backup/watch.sh`) picks up each change.
- **Config history from the engine's files** (#357): the config that
  `config_backup.py` writes turns Oxidized's web listener off, and
  `config_repo.py` reads the engine's `router.db`, its hook's `status/`
  files (`images/config-backup/status.sh`), and its git repository, with
  dulwich (no `git` program, no process). Its `RepoReader` and
  `config_view.ApiReader` are one interface in the web API's shapes;
  `config_backup.reads_repo` picks one (`config_view.ox_client`,
  `poll_reader`). Every Oxidized read goes through a reader, never a raw
  `client.get`. dulwich only parses: every object (blob, commit, tree) is
  read through `config_repo._object` with a size limit checked before it
  inflates, and dulwich's tree functions get the bounded `_Bounded`, never
  the store; the history walk is patchbay's own, along one line of
  commits, stopping at a merge and at `WALK_MAX`, `WALK_OBJECTS`, and
  `WALK_BYTES` (one `_Total` for the whole walk).
  `config_repo.py` never writes: `tests/test_read_only.py`
  limits its dulwich imports and calls, and `tests/test_config_repo.py`
  compares every surface's output from both readers on one history.
- **The MCP server answers from the pages' builders** (`mcp_server.py`,
  ADR-0004): one tool set, served over Streamable HTTP at `/mcp` and over
  stdio by `patchbay mcp`. Each tool calls the function its page uses —
  never its own copy of the logic — opens the database `mode=ro`, and returns a typed
  model of named fields, so a new column never leaks into an answer. Config
  text leaves only through `config_diff`, registered only with
  `PATCHBAY_MCP_CONFIG_DIFFS=on`. Every surface (pages, snapshot, MCP) shows
  config text through `config_view.shown_text`, which runs
  `snapshot.scrub_config`; a test fails if anything else calls the scrubber.
- **Alerting is one engine over the attention rules** (ADR-0003):
  `attention.py` decides what is wrong; `alerting.run()` diffs those items
  against the `alerts` table each poll (pending, active, silenced, cleared) and
  logs every transition to `alert_events`; `alerting.dispatch()` sends
  through `transports.py` (`kuma`, `generic`) only after the poll commits,
  so a dead receiver never holds the database. Rules, transports, and
  silences are database rows edited on /alerts, not env vars. Add a check
  as an attention rule, never as a second rule set. `db.record_boot` (#468)
  also writes a `rebooted` event to `alert_events`: history only, with no
  alert, so it opens nothing and notifies no one.
- **Each collector owns its rows** and must both prune what its source stops
  reporting (see vsphere VM retirement) *and* retract what a better source
  supersedes. It writes through the `db` helpers, which are the plugin
  contract; the tables aren't (#643). A row that was right when written goes wrong the moment another
  collector is configured (vsphere's `Network adapter N` vs the firewall's
  `vmx0`). Upsert-only stores rot: nothing lies, things just never leave. The
  add-an-integration-later path is the only way to catch this; CONTRIBUTING.md
  has the method.
- **Tunnels are objects, not interfaces**: firewall VPN tunnels live in the
  `tunnels` table (type, peer, status — never key material, not even public
  keys); tunnel interfaces (`wg*`, `ovpn*`, `ipsec*`, `tun_wg*`) stay out of
  the port model. Each type refreshes-by-replace only when its endpoint
  answered — `None` (403/404, missing plugin) keeps the last good rows, and
  so does an answer without a list of rows (`collectors.type_listing`,
  #220);
  answered-empty is truth and prunes. WireGuard status derives from handshake
  age (fresh / idle / down). On the routed view a subnet reachable through a
  tunnel rails off the tunnel node; that reachability *is* its participation.
- **Merge rules in `normalize._merge_group`** encode "fresh beats stale, real beats
  placeholder": junk values (`generic`, `amd64`, …) count as absent; versioned OS
  beats a bare fingerprint; status comes from the row with the freshest `last_seen`;
  the device and interface fold lists must name every column (forgetting one
  silently drops data — this bit us with `ip6`, then again with the #44
  `cpus`/`mem_bytes` specs). Colliding port rows on a duplicate fold by the same
  doctrine: identity fields (ip, ip6, mac, description, ifindex) fill the
  primary's gaps whatever their age, liveness fields only when the duplicate
  is fresher — a device LibreNMS re-creates by FQDN every poll would otherwise
  lose the addresses only the firewall collector writes on any partial poll.
- **The MAC table keeps its VLAN.** `fdb` rows are keyed by the VLAN a MAC was
  learned in (LibreNMS reports it per entry; 0 = the platform didn't say). The
  routed view places a MAC by that VLAN first and falls back to the port's
  access VLAN only when it is 0 — a trunk is ambiguous without it. A MAC that
  resolves to no hostname or address anywhere is counted, never drawn: it is
  usually a bond member or kernel port of a host already on the map.
  LibreNMS keeps an entry for days after the switch dropped it: the collector
  skips those in a VLAN the MAC has left (`_current_fdb`). A newer entry on
  another switch in the same VLAN contradicts nothing: it can be the uplink.
  So an entry is a sighting at its `seen_at`, never at the poll that read it:
  `normalize.MacEntries` holds the ages (to the switch's latest read, not to
  now) and says when an entry elsewhere supersedes it (#569); a port of another
  switch that leads back to the entry's own never does.
- **Some ports lie by design.** A mirror/SPAN destination (`port_roles.role =
  'monitor-dst'`, parsed from the running-config) transmits copies of other
  ports' traffic: its MAC table describes the rest of the fabric, so it's
  excluded from FDB inference or it grows a phantom switch. Nothing can
  discover its far end — a declaration is the only possible answer, and the
  map labels the port so that reads as intended rather than missing.
- **A guest can't see its own VLAN tag**: the vSwitch adds and strips it, so a
  firewall VM reports no 802.1Q. `vnic_vlans` (hypervisor port group VLAN, keyed
  by NIC MAC) plus `normalize._apply_vnic_vlans` resolves that onto real
  interfaces; MAC is the join between vCenter's "Network adapter 1" and the
  firewall's `vmx1`. Config-parsed membership always wins; this fills silence.
- **Link evidence model**: `source` on a link records *who reported it* — `lldp` >
  a controller (`unifi`) > a cable source > a hypervisor's hint
  (`vsphere-hint`) > `fdb-uplink` supersede per port (one cable per port); `declared`
  comes from the `cables` setting and is pruned when undeclared; `fdb-inference`
  links lead to inferred unmanaged switches, whose device rows carry
  `source = 'inference'`. Nothing reports an unmanaged switch, so its stored
  status is always up: show a device's status and `last_seen` through
  `device_view.as_shown`, which judges it by its feeding port. The alert
  rules read the stored row. The map's
  `virtualized` edge (a firewall or router VM to its hypervisor) is never
  stored: `device_view.virtualized_links` derives it. The topology legend
  maps color = reporter, dash = stated vs inferred; the load view strips both.
  A flood guard drops discovery neighbors on ports that already have a discovery
  link to a managed switch (M4300 ISDP floods received CDP). `passed_on.py` (#678)
  does it by protocol for neighbors that patchbay doesn't have: where LLDP names a
  switch on a port, one heard there only over CDP is behind it. Devices that it has are
  the flood guard's: other sources place those. `links` has no protocol,
  `neighbor_reports` does: never test one in a page or an alert rule.
- **Graph proxy** (`/graph` in `web.py`): LibreNMS API token stays server-side;
  SVGs are recolored in transit (`GRAPH_RECOLOR`) because LibreNMS ignores theme
  params for series/grid; health graphs are gated on the sensor endpoints since
  LibreNMS happily renders empty axes.

- **Snapshots** (`snapshot.py`): reuse the live UI's `build_topology_graph()`,
  `build_routed_graph()`, and `fetch_graph_image()` — never reimplement a
  view for the snapshot, or the two drift. The maps live in
  `templates/_topomap.html` and `_routedmap.html`, shared by both; set
  `snapshot = true` before including them. Both map scripts share one page
  there, so the routed renderer runs inside a function scope and keeps its
  state in memory (the URL is the topology's). `font_url` is the one style
  knob the snapshot overrides (the bundled typeface as a data URI, like d3).
- **The routed view is one renderer on two axes** (`_routedmap.html`): geometry is
  laid out in lane space (u along the networks, v across) and mapped onto the
  screen as horizontal lanes or, with `?axis=v`, vertical rails with the
  internet at the top — never two drawings. Its data (`routed.py`) is pure and
  unit-tested: one wireless box, one virtualization box named after the vSphere
  server (a guest router draws inside it), every router in a routing tier
  (columns from lane spans, uplink included, default-route holders last, a cloud
  per default route), single-homed hosts as ×N chips, and
  the host-placement evidence order in docs/architecture.md — observation
  places, IPAM only names and fills, powered-off VMs and down devices don't
  count. Every placement rule has a scenario test in tests/test_routed.py; add
  one when changing how hosts, addresses, VLANs, or MACs are captured. What
  the renderer draws is tested too: tests/test_routed_drawing.py runs the
  page's script in Node with a stub DOM (skipped without Node).
- **The frontend stays frameworkless**: Jinja templates + vanilla JS + one
  vendored d3, no build step, no npm; a graph framework would break the
  snapshot-reuses-the-live-template guarantee. Color = reporter on edges stays authoritative — new visual
  channels must not reassign it; chips and zones are deliberately neutral
  or role-colored, never reporter-colored. Every map toggle is a URL state
  key (ADR-0001's table), and the snapshot runs the same template.
- **Navigation is data**: `NAV`, `NAV_FOOT`, and `NAV_ICONS` in `web.py`; the rail in
  `base.html` renders from them. Groups are named for the question a page
  answers (Network: what's out there and how it's wired; Records: what the
  documentation says and whether the network agrees), never for the mechanism
  — a page that fits neither is the case for a third heading, not a longer
  list. Ops, Settings, and sign-out are utilities and live in the rail's foot. The
  totals sit under Overview: the gateways first when there are any (`attention.gateway_totals`),
  then the devices it shows as cards (`attention.OVERVIEW_ROLES`, one list for both), then
  the VMs apart (`attention.device_totals`). All are delivered to every render
  by the `_shell_context` context processor — never per handler; the Alerts
  entry's count comes the same way, from `alerting.open_count`, one read of
  the engine's `alerts` table, never an `attention_items` run. The lit
  entry comes from the path prefix, so drill-downs keep their section; a page
  that sets `bare = true` (login) gets no rail and no shell grid.

## Gotchas

- 32-bit ifSpeed wrap: 10G shows up as 1410065408 (or 1410000000) — `WRAPPED_SPEED`
  in the librenms collector unwraps known tiers.
- M4300 config parser: bare `switchport mode trunk` means *all* existing VLANs tagged,
  native 1.
- LLDP port-ids that are MAC strings are normalized to `?` at ingestion, or they
  block link fusion.
- LibreNMS's `last_polled` is ISO 8601 in UTC from 26.11
  (`2026-12-14T21:57:12.000000Z`) and local `YYYY-MM-DD HH:MM:SS` before
  it: read it with `db.polled_time` (`local=True` to accept the older form),
  never a format of your own (#478).
- ESXi standard vSwitches speak CDP only (LLDP needs a dvSwitch); CDP advertisements
  source from the vmnic's own MAC.
- **Inline SVG needs `/>` intact.** The HTML parser only self-closes a tag in
  foreign content when the slash and bracket are adjacent, so the whitespace-eating
  `.../\n  ><g ...` style leaves the element *open* and nests the rest of the
  drawing inside it, where it renders nothing. Cost an hour on the header mark;
  the page still returns 200, so only a screenshot catches it.
- Verify UI changes by screenshotting, not by reading markup:
  `.venv/bin/python scripts/screenshots.py --out artifacts/shots/<change>` seeds the
  demo, serves the checkout's code, and photographs pages with headless
  Chrome (`--pages`, `--widths`; 600px exercises the collapsed rail). It
  exits 1 if a page fails.
- Python changes break a running dev server's *templates* before its code:
  templates hot-reload and immediately reference whatever new global `web.py`
  registers, so the old process 500s on every page until restarted.

## Releasing and deployment

The version lives only in `src/patchbay/__init__.py`. A release is one
commit, `Release X.Y.Z`, that reaches `main` through a pull request like any
other change: the `required checks` ruleset rejects a direct push to `main`
until `pytest`, `build`, `upgrade`, and `stack-test` pass, and nobody bypasses it. The
commit:

1. Bumps `__version__`.
2. Renames `## [Unreleased]` in `CHANGELOG.md` to `## [X.Y.Z] — YYYY-MM-DD`
   and opens a new empty `## [Unreleased]` above it.
3. Regenerates the live demo, with no site config loaded:
   `PATCHBAY_ENV=/dev/null patchbay demo --db /tmp/demo.db &&
   PATCHBAY_ENV=/dev/null PATCHBAY_DB=/tmp/demo.db patchbay snapshot --out docs/demo-snapshot.html`
4. Updates the test count above.
5. Regenerates the stack files, `compose.yaml` and `compose.app.yaml`, and
   the Podman unit bundle in `quadlet/`:
   `PYTHONPATH=src python scripts/stack_file.py`. `scripts/check_bundle_parity.py` (the `pytest` and `stack` checks) compares
   the units with `docker compose config`; a new service or a changed value
   that it reports needs a fix, or an entry in its `ALLOWED` list with a reason. The stack files change only
   when `stack/compose.template.yaml`, `stack.REVISION`, or the default tag
   changes; the tag follows the version (`latest` before 1.0, then the
   major), so the 1.0.0 commit switches them to `1`. The units name the
   release itself (`Image=...:X.Y.Z`), so every release changes them. The
   `stack` check fails on stale files.
6. Checks the upgrade notes: each change that asks the operator to do
   something (a setting to choose, work in another system, a thing to
   confirm) has a `[[note]]` in `src/patchbay/upgrade_notes.toml` with
   `release = "X.Y.Z"`, and says the same thing as the **Upgrade notes** in
   its changelog entry. The image ships the data, and **Ops** lists the
   notes of every release an upgrade crossed.

Open the pull request, wait for the four checks, and merge it with
`gh pr merge --rebase`. A rebase merge rewrites the commit, so tag the
commit on `main`, not the branch: `git pull --ff-only`, check that the head
is `Release X.Y.Z`, then `git tag vX.Y.Z && git push origin vX.Y.Z`.
The tag push publishes the image: `container.yml` publishes
`ghcr.io/dsmorgan/patchbay` as `X.Y.Z`, `X.Y`, and `latest` for amd64 and
arm64, and from 1.0.0 also the major tag `X` (a push to `main` publishes
`main` and the short SHA). After the build, check each tag, including the
major tag from 1.0, with `docker buildx imagetools inspect
ghcr.io/dsmorgan/patchbay:<tag>`: the digest must match `X.Y.Z` and both
platforms must be listed. The same tag push publishes the two engine images, `ghcr.io/dsmorgan/patchbay-monitor` and
`ghcr.io/dsmorgan/patchbay-config-backup` (the `engine-images` jobs in
`container.yml`, built from `images/`), with the same tags for amd64 and
arm64. Run the same `imagetools inspect` for both images on every tag, and
check that `X.Y.Z` and `latest` (and `X` from 1.0) show one digest and both
platforms. The first publish of each package is private on GitHub: make it
public once, in the package settings. Before tagging, look at the pinned
engine versions in `images/*/Dockerfile` and merge or decline Dependabot's
open engine updates: an engine's security update ships as a patch release,
even when patchbay's own code didn't change. The `stack-test` workflow (`stack-test.yml`, #338) starts the whole stack file
with the images that the commit builds, from the setup code to a good poll, and
upgrades a running stack from the previous release's `compose.yaml` (`stack-upgrade`); its
`podman-boot` job boots the unit bundle. It
runs on the release pull request and on the push to `main`, because the commit
changes the version, and not on the tag (#740). Its `stack-test` check reports on every pull request and push to main (it passes without running the stack when no relevant path changed), so it is a required check: the release pull request can't merge until it passes. To run it on
another branch, use `gh workflow run stack-test.yml --ref <branch>`. MariaDB and Redis are pinned by digest in the stack file's
template: Dependabot proposes each update, and `.github/dependabot.yml` says
how to take one.

Before you create the GitHub release, check that the stack really ran and
passed on `main` for the tagged commit:

```bash
sha=$(git rev-parse 'vX.Y.Z^{commit}')
id=$(gh run list --workflow stack-test.yml --branch main --event push \
  --commit "$sha" --json databaseId -q '.[0].databaseId')
gh run view "$id" --json jobs -q '.jobs[] | "\(.conclusion) \(.name)"'
```

All six jobs must say `success`: `changes`, both `stack-test-matrix` legs,
`podman-boot`, `stack-upgrade`, and `stack-test`. A green `stack-test` alone
isn't enough, because it also passes when the path filter skipped the other
jobs, which then say `skipped`. An empty conclusion means that the job is still
running: wait with `gh run watch "$id"`. A later push to `main` cancels a run
that's still going, and the later run doesn't count for this commit. Run the
cancelled one again with `gh run rerun "$id"`, after any newer stack test on
`main` ends, because the rerun cancels it. For a failed job, use
`gh run rerun "$id" --failed`.

Create the GitHub release `X.Y.Z` with the changelog section as its body. Publishing it runs
`release.yml`, which checks the stack files and the unit bundle of the tag's
commit and attaches `compose.yaml`, `compose.app.yaml`, and
`patchbay-quadlet.tar.gz` to the release; check that all three assets are
there, since the quick start downloads them from
`releases/latest/download/`, which answers 404 for the minute between the
publish and the upload. To attach them again, run the workflow by hand
with the tag. The image
runs as uid 10001; docs/deployment.md covers the compose services,
permissions, upgrades, and backups.

0.9x releases are normal GitHub releases, not pre-releases: the release
lookups (CI and the update check) ignore pre-releases.

For the 1.0.0 release, the stack files switch to the major tag in the
release commit itself (step 5). The same commit raises `stack.REVISION`, so
that Ops reports a kept file as behind and shows the refresh command, and
you regenerate the stack files and `quadlet/`. Users get the files as
release assets, which `release.yml` attaches only when you publish the
release, after the build.
