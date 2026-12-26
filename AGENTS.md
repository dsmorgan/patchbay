# AGENTS.md — patchbay

Working notes for AI-assisted development, in the cross-tool `AGENTS.md` convention. Read
[docs/architecture.md](docs/architecture.md) first. Then, as you need them:

- [docs/collectors.md](docs/collectors.md): the plugin contract, with its details in
  `docs/dev/plugin-*.md`. `docs/dev/in-tree.md` is for a built-in collector.
- `docs/dev/`: `database.md`, `engines.md`, and `credentials.md` (what the stack does inside),
  `host-placement.md`, and [releasing.md](docs/dev/releasing.md).
- [docs/README.md](docs/README.md), the index of the user pages. `docs/configuration.md` and
  `docs/deployment.md` only hold the headings that released versions link to: add nothing there.
- `docs/adr/`, the decisions: 0001 page shell, 0002 routed view, 0003 alerting, 0004 MCP, 0005
  settings, 0006 upgrades, 0007 managed engines, 0008 plugin contract.

Personal notes go in `CLAUDE.md` or `CLAUDE.local.md`, both gitignored, never here.

## The two-repo split (absolute rule)

This repo is public and site-agnostic. Everything that describes the real network (hostnames, IPs,
credentials, configs, DB files, fixtures) lives in the private site repo at `../patchbay-site`, with
the real `.env`, and is never committed here. `.env.example` lists the common variables. Before you
commit, check that nothing site-specific leaked into code, tests, or docs: fixtures use invented
names, RFC 5737/3849 addresses, and locally administered MACs (`02:...`), as `demo.py` does.

## Dev workflow

### Set up and run

- Install with `uv sync --locked --all-extras` into `.venv`. Use uv, not pip, which the venv may not
  have. After you edit dependencies in `pyproject.toml`, run `uv lock` and commit `uv.lock`: the image
  build refuses a stale lock.
- Run the live instance:
  `PATCHBAY_ENV=../patchbay-site/.env PATCHBAY_DB=../patchbay-site/data/patchbay.db .venv/bin/patchbay web --host 127.0.0.1 --port 8080`
- `patchbay poll` runs one cycle (`--source NAME`, repeatable, limits it). `patchbay poller` repeats
  it every poll interval. Nothing on a dev machine polls unless you run it.
- `patchbay demo` writes demo data to `./demo.db` (`--db PATH` for elsewhere) and ignores
  `PATCHBAY_DB`, so set that for the commands that read it: `PATCHBAY_DB=demo.db patchbay web`.
  `scripts/demo.py` runs the demo in a container on port 8113: the published image, or this checkout
  with `--build`.
- Templates hot-reload, but **Python changes need a server restart**. Until then, a new template can
  use a global that the old process lacks, and every page answers 500. Changed `.env` values need a
  restart too, because dotenv fills only *missing* variables. Settings in the database and built-in
  sources in the env file don't.
- To check something without the server, use FastAPI's `TestClient` on a demo database or a copy made
  with `patchbay backup`, never the live file: handlers run `db.init`, which migrates it.
- **Put worktrees beside the repo** (`../patchbay-wt-<topic>`), never inside it, and test the
  worktree's code explicitly. The main checkout's editable install points at its own `src/`, so plain
  `pytest` silently tests the wrong code. Run
  `PYTHONPATH=$PWD/src <main checkout>/.venv/bin/python -m pytest -q`, the same with `-m patchbay` for
  the CLI, and scripts with that interpreter. Never add `-I`, which ignores `PYTHONPATH`.

### Test

- `pytest` runs 8988 tests, with no network and a hermetic environment (the `clean_env` fixture).
  `-n auto` cuts a full run from about 10 minutes to 3. New tests must be safe in parallel: no fixed
  ports, and no shared paths outside `tmp_path`.
- Every normalizer bug family has a regression test: add one when you fix anything there.
- The linearity tests (`assert_linear`, for `scrub_config`, `redact_xml`, and `hide_userinfo`) measure
  time. Heavy load can fail one, so rerun it alone.
- A test that runs for 120 s dumps every thread's stack: read the dump to find a hang. At 240 s
  (`TEST_LIMIT_S`) the run stops, with no junit or coverage file. CI stops the job at 15 minutes.
- `tests/test_docs_links.py` checks links into the docs. Give a new link from the app to them an entry
  in its `REQUIRED` list, and never remove one. It also fails when a page in `docs/`
  (not `docs/dev/`) passes 1,800 words.
- Check UI changes with screenshots, not by reading markup:
  `.venv/bin/python scripts/screenshots.py --out artifacts/shots/<change>` photographs the demo's pages
  with this checkout's code in headless Chrome (`--pages`, `--widths`; 600px shows the collapsed rail).
  It exits 1 if a page fails.

### Land a change

- Every change, the owner's and a release included, lands on `main` by pull request. The required
  checks are `pytest`, `upgrade`, `build`, and `stack-test`, and nobody bypasses them. The `stack` job
  (stack files and unit bundle) runs too, unrequired.
- Make small, single-topic commits.
- A user-facing change adds a `CHANGELOG.md` entry under `## [Unreleased]` that ends in its issue
  number, `(#N)`. Contributor-only docs, such as this file, don't.
- A change that asks the operator to do or decide something also adds a `[[note]]` to
  `src/patchbay/upgrade_notes.toml`, with the coming release, and a matching **Upgrade notes** bullet.
- After you change `stack/compose.template.yaml` or `stack.REVISION`, run
  `PYTHONPATH=src python scripts/stack_file.py`, and commit `compose.yaml`, `compose.app.yaml`, and
  `quadlet/`. The `stack` check fails on stale files. A difference that
  `scripts/check_bundle_parity.py` reports needs a fix, or an entry in its `ALLOWED` list with a
  reason.
- `stack-test` also passes when no relevant path changed. To run it on a branch, use
  `gh workflow run stack-test.yml --ref <branch>`.
- To make a release, follow [docs/dev/releasing.md](docs/dev/releasing.md).

## Code map

A poll is `poll.run_cycle`, which both `cli.cmd_poll` and the /ops Poll button call. It runs each
configured collector and then `normalize()`, and commits each source on its own. A closing normalize
pass, the alert engine, and the poll record follow. Notifications and snapshots go out after the
commit (`poll.deliver`). Change the cycle there, never in a caller.

Collection and the model:

- `collectors/`: one module per source, which writes raw observations through `db.py`'s upserts.
- `source_kinds.py`: what kind of source each one is, from the collector, stored by the poll.
  `link_sources.py`: the link tiers, map labels, and colors, worked out from the kinds.
- `normalize.py`: one real device = one record. It merges duplicates, fuses half-links, applies
  declarations, places endpoints, infers unmanaged switches, and expires stale evidence.
- `chosen_roles.py`: the role someone chose for a device, laid over `devices.role` by each normalize
  and each save. Collectors and the merge see the role that patchbay worked out
  (`db.uncover_roles`): a new helper that writes or reads a role during a collection calls that first.
- `db.py`: schema and migrations (`db.init`), upserts, boot times (`record_boot`), the poll lease, and
  `app_state`. `readonly.py`: every `mode=ro` open.
- `ports.py`: `port_kind`. `passed_on.py`: neighbors that a switch passes on.

Settings and sources:

- `config.py`: `load_settings()`, the `Settings` that collectors and the normalizer read.
- `settings_store.py`: the settings that the database owns: their table (`SETTINGS`), the first start's
  seeding, the TOML file, and history.
- `settings_view.py`: each setting's words and inputs (`TABLES`, `SINGLES`), and its edits, which
  `change` runs. `settings_nav.py`: the sections at `/settings/<slug>`, the search index, and each
  section's state and problem count.
- `shortcuts.py`: links to Settings from other pages.
- `sources.py`: the built-in sources' fields and variables, who may edit them, and what may not move
  without the credential. `source_view.py`: their part of /settings. `source_check.py`: **Test
  connection**. `plugin_settings.py`: a plugin's declared fields.
- `vault.py`: the key file, and encryption of credentials and webhook URLs.
- `wizard.py`: the setup wizard: which installs get it, and how far it got.

Managed engines:

- `managed.py`: which engines the stack runs, from the `link` volumes. `stack.py`: the stack file and
  its `REVISION`. `stack_health.py`: Ops' engine cards and the support bundle.
- `devices.py`: the managed monitoring engine's device list: the add and the removal from
  **Settings**, and the poll's restore step (`poll._restore`), which adds again each device that the
  engine lacks. `device_form.py`: what **Add a device**'s form means. `device_rename.py`: a device's
  new name.
- `name_lookup.py`: DNS lookups that a page asks for, with bounded threads and time.
- `snmp_rotation.py`: a new or another SNMP secret for devices in use. The engine's side is
  `images/monitor/setup.sh` (`rotate-snmp`) and `rotate-snmp.php`.
- `adopt.py`: the devices that the monitoring engine has and patchbay's list doesn't.
- `config_backup.py` writes the managed config backup engine's files, and `config_repo.py` reads its
  history. `login_view.py`: the logins on Settings. `host_keys.py`: the SSH host keys that the engine
  records, and the request to forget one. `backup_state.py`: how each device's backups stand.

Pages and answers:

- `web.py`: the FastAPI app: routes, nav, the `/graph` proxy, `/healthz`, the `/mcp` mount, and
  `build_topology_graph`, which the snapshot and the MCP `links` tool import.
- `device_view.py`, `alert_view.py`, `config_view.py`, `find.py`, `routed.py`, `spare_ports.py`, and
  `addresses.py` build the pages' data, without the framework.
- `mcp_server.py`: the read-only MCP tools, on those same builders.
- `attention.py`: the check rules. `alerting.py`, `transports.py`, `silences.py`,
  `expected_tunnels.py`, and `known_cables.py`: the alert engine around them.
- `snapshot.py`: the break-glass HTML, and `scrub_config`. `retention.py`: tiered keep. `redact.py`:
  secret redaction. `config_document.py`: the stored form of a config that a plugin hands to
  `db.save_config`.
- `auth.py`, `access.py` (setup mode, and the password in the database), and `mcp_token.py`.

Upgrades and backups:

- `premigrate.py` and `release.py`: the pre-upgrade backup, and the recorded release.
  `upgrade_notes.py`: the notes in `upgrade_notes.toml`.
- `scheduled_backup.py`: the daily database backup, and **Back up now**.

## Rules: the network and the engines

- **Read-only, permanently.** Nothing patchbay runs may change a network device.
  [ADR-0007](docs/adr/0007-managed-engines.md) sets the boundary for writes to the engines that the
  stack runs.
  - Collectors and the pages that fetch from sources send GETs only. The only POSTs are UniFi's session
    login and Omada's token request. Read OPNsense's `search*` endpoints with GET, even though they accept POST.
  - `tests/test_read_only.py` enforces it. Each collector's requests must be GETs to paths on its
    list. Every call of a write verb, and every import of a raw network or process module (`socket`,
    `subprocess`, `urllib.request`, ...), must be on a list with its reason. No `getattr` may compute
    its name. The vSphere collector may call only read methods. A new endpoint, or a new write to an
    engine, gets its entry there in the same change.
  - `/ops/rediscover` is the one action that patchbay asks of a source: it queues a LibreNMS
    rediscovery, which changes nothing on the devices.
  - Pinning (`pin_ips.py`) sets one LibreNMS device setting, `overwrite_ip`, to the device's DNS
    address, with the token that patchbay polls with. Only `cli.py`, `poll.py`, and `web.py` import
    it, inside the functions that the test lists: `patchbay pin-ips`, the poll's pin step
    (`poll._pin`, only in mode `once` or `follow`), and the two /ops pin requests (refused in mode
    `off`). Never a collector, another page, or the MCP server. `pins.py` holds the words, saved state,
    and ownership, and sends nothing.
  - Only `web.py`'s device changes from **Settings**, which take a signed-in session, and the poll's
    restore step import `devices.py`.
- **DNS fallback** (`dns_fallback.py`) acts only inside a source's own connection
  (`dns_fallback.Scope`), for that source's hostname with a dot, and only on `socket.gaierror`. It
  serves the address that the name last resolved to. Failing that, it serves IPAM's one address under
  exactly that name, and only for an HTTPS request with the certificate checked, on the source's own
  port. Clients keep the hostname for TLS and `Host`. Webhooks, sign-in, **Test connection**, and every
  other lookup get DNS alone. `pin_ips` bypasses the fallback (`dns_fallback.lookup`), or a remembered
  address would become a pin.
- **`name_lookup.py`** never offers some addresses. Its socket calls are in `dns_fallback.py`. Tests
  get no answers unless they patch `_resolve` or `_reverse`.
- **One way to add a device.** `device_form.settle` is the one gate to the engine, by the table in its
  docstring. A page that asks a question carries no marker, so nothing is sent until someone answers.
  Add no other path past it, and change the table and the random walk in `tests/test_device_form.py`
  with it.
- **A device that gave no details.** LibreNMS takes an SNMP error as an answer, and fills in the
  hostname (`devices.gave_nothing`). The add's answer, setup, Settings > Devices, and Overview's other
  devices say so. Its status is still up everywhere, and no alert says it.
- **Devices and their SNMP credentials are settings** (`DEVICE_SETTINGS`). Only `change_devices` and
  the command line's import change them. The secrets are sealed in `snmp_secrets`, never in an entry.
  **Edit** (`/settings/devices/edit`) saves the credential first.
- **Renaming a device.** `devices.rename` holds the poll lease and has the engine rename it. `save`
  then moves everything that patchbay stores by name, in one transaction.
  - A new table or `app_state` key that is keyed by a device's record name goes in
    `normalize._rename_refs` or `_move_record`. One keyed by its hostname goes in `_move_state`. A
    setting with one entry for each device or port goes in `ONE_FOR` too.
  - `begin` notes the rename first, and the restore step ends one that stopped halfway, by the
    engine's device id. While it is open, no other device can take the new name (`claimed`).
  - The engine gets the device's address as its IP override before the new name
    (`devices._hold_address`), because LibreNMS polls a device without one at its hostname.
  - A device's `was` field keeps its earlier names. Their config history is the device's, so no other
    device may take one.
- **SNMP secrets change through the engine.** The request goes through `rotation.write_snmp`, the one
  request file with a secret. patchbay saves only after the engine says done for the nonce that it
  waits for (`settings_store.save_rotated_snmp`). Giving one device another credential (`ask_device`)
  takes the same path, as `assign` in place of `snmp`, which an older engine refuses. One change runs
  at a time across both.
- **Adoption** (`adopt.py`) plans and checks, and the Settings route saves through `change_devices`. It
  never imports `devices.py`, and writes nothing to an engine. Nothing reads a hand-written `router.db`
  or Oxidized config: the switch to patchbay's files (`/settings/logins/switch`) calls
  `config_backup.ask_keep`, so the next write keeps a copy of each by its bytes alone.
- **Config backup files.** `config_backup.py` is the one module that writes the managed engine's folder
  (`/run/patchbay/configs`), only for a managed, polled engine, and only over files that start with its
  mark. The engine image's watcher (`images/config-backup/watch.sh`) picks up each change.
- **Host keys.** patchbay reads those that the engine records (`images/config-backup/hostkeys.rb`), and
  asks it to forget one through the `requests-config-backup` volume. It never contacts a device.
- **Config backup states.** `backup_state.py` is the one place that maps the engine's errors, by class,
  never by their text. The engine tries a changed line again by itself (`listing` in `hostkeys.rb`):
  never make it do so from how a run went, or a refused login would loop.
- **Config history** comes from the engine's own files (`router.db`, the hook's `status/` files, and
  its git repository), because `config_backup.py` turns Oxidized's web listener off.
  - Every Oxidized read goes through a reader, never a raw `client.get`: `config_repo.RepoReader` or
    `config_view.ApiReader`, one interface, which `config_backup.reads_repo` picks.
    `tests/test_config_repo.py` compares every surface's output from both.
  - dulwich only parses. Read every object through `config_repo._object`, which checks a size limit
    before it inflates, and give dulwich's tree functions the bounded `_Bounded`, never the store. The
    history walk is patchbay's own: one line of commits, which stops at a merge and at `WALK_MAX`,
    `WALK_OBJECTS`, and `WALK_BYTES` (one `_Total` for the whole walk).
  - `config_repo.py` never writes. `tests/test_read_only.py` limits its dulwich imports and calls.

## Rules: collectors and the model

- **Collectors are plugins**, registered with `register()`, or from other packages through the
  `patchbay.collectors` entry-point group. They write raw observations, and never resolve conflicts:
  that's `normalize.py`'s job. `collect()` runs in the caller's transaction: raise on failure, never
  `conn.commit()`, and make every network call before the first write, because the write lock lasts
  from there to the commit and the UI waits on it.
- **Core never compares a source with a collector's name.** Go by the kind, or add the place and the
  reason to `ALLOWED` in `tests/test_plugin_contract.py`.
- **Each collector owns its rows.** It must prune what its source stops reporting, *and* retract what a
  better source supersedes: a row that was right goes wrong the moment another collector is configured.
  Only adding an integration later catches this, and CONTRIBUTING.md has the method. Collectors write
  through the `db` helpers, which are the plugin contract. The tables aren't.
- **Evidence ages out.** Non-declared links and inferred switches expire after `EVIDENCE_TTL` (2h;
  `HINT_TTL` gives a hypervisor's hints 24h) without a refresh. The exception is a link that touches a
  down or notresponding device, whose silence explains it (`normalize._outlived`). Declared rows live
  and die by the stored declaration only. `known_cables` remembers stated cables past the TTL, so a
  pulled cable keeps alerting: it's the alert's memory, never the map's.
- **Identity vs liveness.** Names, MACs, and addresses are worth recording even from a stale source.
  Speed and oper-status are liveness: omit them rather than write them stale. Omitted means "no
  opinion" in `upsert_interface`, so the last good value stands.
- **No cable ends on a kernel port.** `port_kind` returns `kernel` for vmk*/vswif*/VM adapters. Their
  MACs say *which host* a switch port leads to, but the physical end is the pnic, so such link ends
  become `?`. When several interfaces share a MAC, the physical one wins.
- **Merge rules** (`normalize._merge_group`): fresh beats stale, and real beats placeholder.
  - Junk values (`generic`, `amd64`, …) count as absent, a versioned OS beats a bare fingerprint, and
    status comes from the row with the freshest `last_seen`.
  - The device and interface fold lists must name every column. A forgotten one silently drops data.
  - When port rows collide, identity fields (ip, ip6, mac, description, ifindex) fill the primary's
    gaps whatever their age. Liveness fields do so only when the duplicate is fresher.
- **Links say who reported them.** Per port, one cable: `lldp` > a controller (`unifi`, `omada`) > a cable source
  > a hypervisor's hint (`vsphere-hint`) > `fdb-uplink`. `declared` comes from the `cables` setting.
  `fdb-inference` leads to inferred unmanaged switches, whose device rows have `source = 'inference'`.
  - Nothing reports an unmanaged switch, so its stored status is always up. Show a device's status and
    `last_seen` through `device_view.as_shown`, which judges it by its feeding port. The alert rules
    read the stored row.
  - The map's `virtualized` edge (a firewall or router VM to its hypervisor) is never stored:
    `device_view.virtualized_links` derives it.
  - A flood guard drops discovery neighbors on ports that already have a discovery link to a managed
    switch. For neighbors that patchbay doesn't have, `passed_on.py` does it by protocol: where LLDP
    names a switch on a port, one heard there only over CDP is behind it. `links` has no protocol, but
    `neighbor_reports` does: never test one in a page or an alert rule.
- **The MAC table keeps its VLAN.** `fdb` rows are keyed by the VLAN a MAC was learned in (0 = the
  platform didn't say). The routed view uses it first, and the port's access VLAN only when it is 0. A
  MAC that resolves to no hostname or address is counted, never drawn.
  - LibreNMS keeps an entry for days after the switch dropped it. The collector skips those in a VLAN
    that the MAC has left (`_current_fdb`). A newer entry on another switch in the same VLAN
    contradicts nothing: it can be the uplink.
  - An entry is a sighting at its `seen_at`, never at the poll that read it. `normalize.MacEntries`
    holds the ages (to the switch's latest read, not to now), and says when an entry elsewhere
    supersedes it. A port of another switch that leads back to the entry's own never does.
- **Some ports lie by design.** A mirror/SPAN destination (`port_roles.role = 'monitor-dst'`) sends
  copies of other ports' traffic, so it's excluded from FDB inference, or it grows a phantom switch.
  Only a declaration can say what is at its far end, and the map labels the port.
- **A guest can't see its own VLAN tag**, because the vSwitch adds and strips it. `vnic_vlans` (the
  port group's VLAN, by NIC MAC) and `normalize._apply_vnic_vlans` fill it in. Membership from a parsed
  config always wins.
- **Tunnels are objects, not interfaces.** VPN tunnels live in `tunnels` (type, peer, status, and never
  key material, not even public keys). Tunnel interfaces (`wg*`, `ovpn*`, `ipsec*`, `tun_wg*`) stay out
  of the port model. Each type is replaced only when its endpoint answered. `None` (403/404, a missing
  plugin) and an answer without a list of rows (`collectors.type_listing`) keep the last good rows, and
  an empty list prunes. WireGuard's status comes from the handshake's age. On the routed view, a subnet
  that a tunnel reaches rails off the tunnel's node.
- **One reader of guest addresses.** Only `addresses.py` reads `nic_addresses`
  (`tests/test_addresses.py` checks).

## Rules: settings and secrets

- **The database owns the settings** (ADR-0005). Every variable in `settings_store.VARS` counts only on
  the first start, which `ensure` runs once under the write lock.
  - Every later write goes through `change`, which records history.
  - The page names an entry by its key and content (`settings_view.row_ids`), so a save on an entry
    that changed since is refused, never merged.
  - Settings, or a first start's settings file, that can't be read are never empty: no poll, seeding,
    or import runs on them.
  - Read-only callers (`/healthz`, the MCP server) use `effective`, never `ensure`.
  - patchbay never writes the env file. Sign-in, HTTPS, and paths stay in it.
- **No new environment variables.** A new setting is an entry in `settings_store.SETTINGS` with an empty
  `Value.var`. The env file keeps only what ADR-0005 lists.
- **Links to Settings** use `url()`, or `settings_url` in a template: never write `/settings#x`. Offer a
  shortcut only where the setting changes that page. Anyone can craft such a link, so it fills only the
  inputs in `settings_view.LINKED`, never a source's, and a snapshot has none.
- **`/settings/export/settings.toml`** downloads the file that the Settings file page previews: same
  `to_toml`, same sign-in gate.
- **The wizard has no save path of its own.** Its screens are parts of Settings, drawn from
  `_read_settings_page` and the shared partials. Their forms post to the Settings routes with `next`,
  which `wizard.safe_return` allows only for a wizard screen. The controller screen's form posts to
  `/settings/source/controller`, over the same save and test as `/settings/source`. What runs the
  network decides which screens there are (`ORDERS`), and no answer means switches. Only premigrate's
  first start of a new stack install writes the marker that offers the wizard, and a restore removes it.
- **A source has one owner** (ADR-0005 rule 4): the env file, until the first start, poll, or settings
  change with sign-in or `PATCHBAY_OPEN_SOURCE_EDITING` on moves every built-in source into the database
  (`settings_store._take_over`), for good.
  - It waits while a source in use can't move (`why_not_moved`). Each service notes what its own
    environment has (`note_env_sources`): pass `ensure` the service whose environment it is, and never
    let one write another's row.
  - An env file without sources is taken over only when someone adds or imports one.
  - A stored doc has a `sources` key only after the move. From then on, `sources.editable` decides only
    whether the UI may edit them, and the server checks it on every route.
- **A saved credential goes only where it was saved for** (ADR-0005 rule 5).
  `settings_store.merge_credentials` enforces it for every way to change a source, and **Test
  connection** goes through it too. The ciphertext names its address and certificate check.
  - Never put a credential, a mask, or a hash of one in a page, an id, history, an export, a log, or an
    error. `sources.hide` hides only the credential of the source that the text came from, because more
    would confirm guesses.
  - A credential that can't be decrypted isn't empty, and its source isn't gone: it stays configured,
    and its poll fails without a request (`collectors.Unusable`).
  - Pass `settings.verify_for(name)` to every client, and never follow redirects.
  - **Test connection** runs in its own process (`source_check.run`), because only killing it bounds
    what a hostile server can do.
- **A plugin's declared settings** (ADR-0008) are in the `plugins` setting, and its credential is in
  `source_credentials`, under the same rules and by the same code. Every setting that isn't a secret
  counts as its address (`sources.place`). Read a value only as what the plugin declares *now*
  (`plugin_settings.resolve`). A text that became a secret is dropped on every read
  (`settings_store.without_secrets`) until `_settle` encrypts it. Escape the plugin's own text wherever
  you show it, and never show its exceptions' text.
- **Config backup logins** (ADR-0007). A password is in `login_secrets`, encrypted for the devices and
  addresses it was saved for (`settings_store.login_targets`). Taking a device away narrows it.
  - A form that gives a login a device, or a new name, encrypts it again without asking (`Typed.gives`,
    `saved_as`). An import never does. A device that waits gets it only from its own form (`seen`, the
    address that the form showed) or with a new password.
  - A password that newly goes to an internet address takes a yes for it. Save logins from the web only
    through `web._confirmed_public`, and decide where a password goes only in
    `settings_store.login_goes`.

## Rules: the database, upgrades, and backups

- **Only a start or a command creates the database**: `premigrate.prepare`, which each calls first, and
  `demo` for its own file. After it, `db.connect` and `db.open_existing` raise `db.Missing` for a missing
  or empty file. Never call `sqlite3.connect` on the database's path yourself. A new command that opens
  the database calls `cli._prepare_database` first.
- **Every `mode=ro` open goes through `readonly.py`**, which first lets SQLite undo a write that a kill
  stopped halfway. Never delete a `-journal` file.
- **Nothing blocks the event loop.** A route that touches SQLite is a plain `def`. One that must stay
  async reads its body in an async dependency, or offloads with `run_in_threadpool`.
- **A GET doesn't write**, apart from `db.init`'s one-time migrations. Pages write only on a POST
  (/settings, /ops, /alerts, map positions, deleting a snapshot or stored config history, **Back up
  now**, sign-in, and /setup). The MCP tools and `/healthz` open the database read-only.
- **One poll at a time across processes**: the `poll_lease` row in `app_state` (`db.claim_poll_lease`),
  not an in-process lock.
- **Upgrades come from 0.49.0 or later** (`release.FLOOR`, ADR-0006), and can skip releases. An older
  database, or one with data and no release record, is refused before anything changes: by
  `premigrate.prepare`, both restores, the MCP tools, and last `db.init` (`release.TooOld`).
  - Add no migration, shim, or check for a database from before 0.49.0, and keep each one that a later
    release needs.
  - A new column goes into `db.SCHEMA`, a migration, and `db.ADDED_SINCE_FLOOR`. A database or backup
    that lacks a column not listed there is refused as damaged (`db.missing_columns`).
  - A test that needs an older database gives it a record from the floor on
    (`db.set_state(conn, release.STATE_KEY, "0.49.0")`), and deletes the record only to test the refusal.
  - What `db.init` stores before the record goes in `release.BEFORE_RECORD`.
- **From 1.0, moves go forward** (ADR-0006). A database that a later minor opened is refused, and the way
  back is `patchbay restore` of the backup that the refusal names (`premigrate.openable`), not
  `--pre-upgrade`.
  - Patch releases of one minor move both ways, so a patch changes no schema.
  - A minor can change or remove what an earlier one reads, with a migration, but not the engines'
    database version, which changes only in a major. A kept older stack file still works.
- **Backups** go through `db.backup`. The daily one and **Back up now** each have their own name and
  retention, so neither removes the other's. `scheduled_backup.holds` says whether a backup has the
  latest settings, devices, and password, and setup offers no other one.

## Rules: sign-in

`PATCHBAY_AUTH` is none, password, or oidc. Auth is a gate, not an identity system: an HMAC-signed
cookie, with its secret in `app_state`. `auth.gate` checks in this order:

1. A host off `PATCHBAY_ALLOWED_HOSTS` gets 400. The MCP SDK's DNS-rebinding check uses the same list.
1. A cross-origin request with any method but GET, HEAD, or OPTIONS gets 403 in every mode, `/mcp`
   included, even with a valid token.
1. A new stack install with no password yet is in setup mode (`access.py`), which serves only `/setup`,
   its restore, `/healthz`, and static files.
1. `/mcp` has its own gate (`auth.mcp_gate`), a bearer token: `PATCHBAY_MCP_TOKEN`, or else the one made
   on **Settings**, kept as a hash. It answers 404 while neither is set, and 401 for a missing or wrong
   token. The cookie never opens `/mcp`, and the token opens nothing else.

`/healthz` needs no sign-in, and says only ok or stale. A session carries its issue time, and
`authenticated_identity` checks its age against the lifetime in force, never `exp` alone:
`PATCHBAY_SESSION_HOURS`, else the value chosen on **Settings**, else 30 days. **Sign out everywhere**
replaces the session generation in `app_state`, which the fingerprint includes once it exists.

## Rules: pages, maps, and answers

- **One builder for each answer.** Each MCP tool (ADR-0004) calls the function its page uses, never its
  own copy of the logic, and returns a typed model of named fields, so a new column never leaks. One
  tool set serves `/mcp` and `patchbay mcp`. Config text leaves only through `config_diff`, registered
  only with `PATCHBAY_MCP_CONFIG_DIFFS=on`.
- **Config text** reaches every surface (pages, snapshot, MCP) through `config_view.shown_text`, which
  runs `snapshot.scrub_config`. A test fails if anything else calls the scrubber.
- **Alerting is one engine over the attention rules** (ADR-0003). `attention.py` decides what is wrong.
  `alerting.run()` compares that with the `alerts` table at each poll and logs every transition to
  `alert_events`. `alerting.dispatch()` sends only after the poll commits, so a dead receiver never holds
  the database. Add a check as an attention rule, never as a second rule set. Rules, transports, and
  silences are database rows edited on /alerts, not variables. A `rebooted` event is history only: it
  opens no alert and notifies no one.
- **Graph proxy** (`/graph`). LibreNMS's API token stays on the server. SVGs are recolored in transit
  (`GRAPH_RECOLOR`), because LibreNMS ignores theme parameters for series and grid. Health graphs depend
  on the sensor endpoints, because LibreNMS happily draws empty axes.
- **Snapshots** reuse `build_topology_graph()`, `build_routed_graph()`, and `fetch_graph_image()`: never
  reimplement a view for the snapshot. The maps are in `templates/_topomap.html` and `_routedmap.html`,
  shared by both: set `snapshot = true` before you include them. Both scripts share one page there, so
  the routed renderer runs inside a function scope and keeps its state in memory. `font_url` is the one
  style value that the snapshot overrides.
- **The routed view is one renderer on two axes**, never two drawings. Its data (`routed.py`) is pure,
  and follows docs/dev/host-placement.md: observation places, IPAM only names and fills, and powered-off
  VMs and down devices don't count.
  - It draws one wireless box, one virtualization box named after the vSphere server (a guest router
    draws inside it), every router in a routing tier (default-route holders last, with a cloud per
    default route), and single-homed hosts as ×N chips.
  - Every placement rule has a scenario test in `tests/test_routed.py`: add one when you change how
    hosts, addresses, VLANs, or MACs are captured. `tests/test_routed_drawing.py` runs the page's script
    in Node (skipped without it).
- **The frontend stays frameworkless**: Jinja templates, vanilla JS, and one vendored d3, with no build
  step and no npm. The snapshot runs the live template, and a graph framework would break that.
- **On the maps, color = reporter and dash = stated vs inferred.** The load view strips both. New visual
  channels must not reassign color. Chips and zones are neutral or role-colored, never reporter-colored.
  Every map toggle is a URL state key (ADR-0001's table).
- **Navigation is data**: `NAV`, `NAV_FOOT`, and `NAV_ICONS` in `web.py`, which `base.html` renders.
  - Name a group for the question that a page answers (Network: what's out there and how it's wired;
    Records: what the documentation says and whether the network agrees), never for the mechanism. A
    page that fits neither is the case for a third heading, not a longer list. Ops, Settings, and
    sign-out live in the rail's foot.
  - The totals under Overview are the gateways first when there are any (`attention.gateway_totals`),
    then the devices it shows as cards (`attention.OVERVIEW_ROLES`, one list for both), then the VMs
    (`attention.device_totals`).
  - `_shell_context` delivers them to every render, never a handler. The Alerts count comes the same
    way, from `alerting.open_count`, never from an `attention_items` run.
  - The lit entry comes from the path prefix. A page that sets `bare = true` (login) gets no rail.

## Gotchas

- 32-bit ifSpeed wrap: 10G shows up as 1410065408 (or 1410000000). `WRAPPED_SPEED` in the LibreNMS
  collector unwraps known tiers.
- M4300 config parser: bare `switchport mode trunk` means *all* existing VLANs tagged, native 1.
- LLDP port-ids that are MAC strings become `?` at ingestion, or they block link fusion.
- LibreNMS's `last_polled` is ISO 8601 in UTC from 26.11, and local `YYYY-MM-DD HH:MM:SS` before it.
  Read it with `db.polled_time` (`local=True` accepts the older form), never a format of your own.
- ESXi standard vSwitches speak CDP only (LLDP needs a dvSwitch). CDP advertisements come from the
  vmnic's own MAC.
- **Inline SVG needs `/>` intact.** With whitespace between the slash and the bracket, the HTML parser
  leaves the element *open* and nests the rest of the drawing inside it, where it renders nothing. The
  page still returns 200, so only a screenshot catches it.
