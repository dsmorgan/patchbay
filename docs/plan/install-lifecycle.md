# Install and lifecycle plan

This plan answers
[issue #311](https://github.com/dsmorgan/patchbay/issues/311): install the
whole stack in one step, upgrade it in one line, and keep the supporting
components out of your way. A
[slide deck](https://dsmorgan.github.io/patchbay/plan/install-lifecycle.html)
([source](install-lifecycle.html)) shows the same plan, and draws the
architecture today, at the target, and at the north star.

**Status on December 15, 2026 (release 0.42.0):**

- [Decisions](#decisions) 1 to 9 are made, and
  [questions](#open-questions) 10 and 11 are answered.
- Phases 1, 2, 2b, 3, and 4 are built and released, and so are the stack
  file, the engine images, the unit bundle, the first-password setup, the
  setup wizard, and the commands they need. 0.42.0 removed `patchbay stack
  check` and the guide to move an existing install, after the one known
  install from before the stack file had moved (#441).
- What is left before 1.0: the hand run of a new install on Podman 5 and a
  rootful Podman install (#346), the removal of the upgrade paths from before
  0.49.0, which patchbay now refuses (#441), and the findings of the review in #499. Phases
  5 and 6 come after 1.0 and haven't started.
- The follow-up work is filed: a tracking issue for each [phase](#phases),
  and an issue for each item of phases 1 to 4 and 2b, in the
  [1.0 milestone](https://github.com/dsmorgan/patchbay/milestone/1).

The build changed some of what the plan says below. These choices were
made on purpose, and the text that follows is still the plan as written
unless a line here says otherwise:

- **Holding a version.** To hold the whole stack, set both `PATCHBAY_VERSION`
  and `PATCHBAY_ENGINES`. The plan names one key.
- **Which revision freezes.** The one that the 1.0.0 stack file ships, with
  `stack.REVISION` raised in that commit, so that **Ops** flags a kept older
  file.
- **Stack revision 2.** `monitor` mounts `requests` read-write, so that it
  removes an SNMP request once it has read it (#415).
- **Two more volumes,** `link-config-backup` and `requests-config-backup`,
  so that the config backup engine never mounts `link`, which holds the
  monitoring engine's token (#411, #425).
- **The debug proxy opens the monitoring engine's UI only.** It asks for a
  password that each start makes, and stops after two hours. The config
  backup engine has no UI to open (#339, #357).
- **Questions 10 and 11 are answered.** Compose 2.20.1 and Docker Engine 24.0
  are the baseline (#337), and SNMP secrets change through a helper in the
  engine image (#415).
- **Devices are added and removed, never edited** (#354). The config backup
  engine records each device's SSH host key at first contact, and checks it
  after that (#425).
- **Podman.** The install is 7 commands and an upgrade is 5. The units pin
  `Image=` to the release, `MYSQL_PASSWORD` goes in `init.env`, and volumes
  are named `patchbay-<name>`, with no move from Docker. netavark is
  required, and Compose's `service_healthy` became start order plus
  `Restart=always` (#344, #348).
- **The previous minor against the current engines** was to be checked from
  1.1 (#428). ADR-0006's amendment of 2026-12-24 dropped that rule: from 1.0,
  patchbay moves forward only, and the way back is the backup (#714).
- **Upgrades start from 0.49.0.** patchbay refuses a database that an older
  release last migrated, and says to run 0.49.x first (#441, ADR-0006's
  amendment of 2026-12-23).
- **What to back up.** The scheduled backup and the key file cover patchbay.
  The config history and the monitoring engine's history sit in other
  volumes, and the guide says how to copy them.

In this plan, "today" means release 0.34.0. Two terms come up throughout:

- An **engine** is a supporting component that the stack runs for patchbay.
  LibreNMS is the monitoring engine, Oxidized is the config backup engine,
  and MariaDB and Redis are the monitoring engine's storage.
- The **stack** is patchbay plus its engines, described by one **stack
  file**.

## Goal

patchbay becomes one managed stack: a stack file that you never edit,
engines that patchbay sets up, and upgrade checks that run inside the image.
After that, native collectors replace the engines, config backup first.

| | Today | Target |
|---|---|---|
| Install from nothing | 21 actions: 9 commands, 8 hand edits in 4 files, 3 actions in the LibreNMS UI, and 1 in patchbay | 7 actions: 4 commands, then 3 setup screens |
| Routine upgrade | 6 commands, plus a file edit if you pin a version, and upgrade notes to read | One line: `docker compose pull && docker compose up -d` |
| Published ports | 3: patchbay, LibreNMS, and Oxidized | 1: patchbay |
| What to back up | 4 places: `patchbay.db`, `patchbay.key`, `data/.env`, and `oxidized/repo/` | 1 scheduled backup, and the key file that you save at setup |
| What you must know exists | LibreNMS and its dispatcher, MariaDB, Redis, Oxidized, two `.env` files, and uid 10001 | patchbay |

The install count covers steps 1 to 6 of the
[deployment guide](../deployment.md). The upgrade evidence is one real NAS
install with a written guide for each of 14 releases in 50 days: 70 numbered
steps and 142 command lines, which is 5 steps, 10 commands, and 10 minutes
for an average release. In the target, 49 of those 70 steps go away, 15
become an upgrade report and review items on **Ops**, and 6 stay with you,
because they are work in another system.

The plan has six parts:

1. **One stack file that you don't edit.** `compose.yaml` is a release asset
   that you download once. Local values go in an optional `.env` with at
   most 8 keys, and local changes go in `compose.override.yaml`. Named
   volumes replace `chown`, a generated secret replaces `MYSQL_PASSWORD`,
   and only patchbay publishes a port.
2. **Role-named engine images, pinned to each release.** `patchbay-monitor`
   (LibreNMS today) and `patchbay-config-backup` (Oxidized today) carry
   patchbay's version, so one pull moves the whole stack to versions that CI
   tested together. A later release can put other software, or nothing,
   behind the same name, and you change nothing.
3. **Setup in the browser.** A new install has no env file. You set the
   first password with a setup code from the container log, and sign-in is
   on from then.
4. **patchbay sets up its engines.** The monitoring engine creates its own
   service account and API token on first start, and passes them to patchbay
   through a private volume. You never copy a token.
5. **patchbay owns the device list.** You add a switch and its credentials
   on **Settings**, and patchbay adds it to both engines. The inventory then
   outlives any engine, which is what makes an engine replaceable.
6. **Upgrade checks inside the image.** The image backs up the database
   before a migration, restores it if the migration fails, refuses the moves
   that [ADR-0006](../adr/0006-upgrades.md) doesn't support, and lists what
   to review afterward.

The plan rules out three approaches:

- **A host script.** It becomes a second product that must run on every
  host operating system, as root, with access to Docker.
- **A controller container with the Docker socket.** The socket is root on
  the host, and patchbay runs unprivileged by design.
- **An all-in-one image.** Every upstream CVE and every in-place database
  upgrade would become this project's job.

## Target experience

### Install

The quick start is four commands:

```sh
mkdir patchbay && cd patchbay
curl -fsSLO https://github.com/dsmorgan/patchbay/releases/latest/download/compose.yaml
docker compose up -d
docker compose logs patchbay
```

The log ends with the address and a setup code:

```text
patchbay  | patchbay 1.0.0, stack revision 1
patchbay  | This install has no password yet.
patchbay  | Open http://<this host>:8113/setup and enter the setup code 4F7K-92QM
```

The browser then asks for three things:

1. **A password.** Enter the setup code and choose a password. Sign-in is on
   from here.
2. **Your first switch.** Enter its address, its SNMP credential, and, if
   you want config backup, a read-only login. patchbay adds the switch to
   both engines and shows what it found.
3. **Its neighbors.** patchbay lists the LLDP neighbors that aren't
   monitored yet. Select the ones to add.

After the third screen, a last screen offers what SNMP can't see: the
firewall, the wireless controller, the hypervisor, and IPAM, each with
**Test connection**. It also shows how to save the key file, and turns on
scheduled backups. You edit no file, nothing needs `sudo`, and you copy no
token.

### Install on Podman

Phase 2b adds an optional path for Linux hosts that run Podman. Docker
installs don't change. The stack ships as a bundle of Quadlet unit files, so
systemd starts it at boot and restarts it on failure:

```sh
mkdir -p ~/.config/containers/systemd ~/.config/patchbay && touch ~/.config/patchbay/.env
curl -fsSL https://github.com/dsmorgan/patchbay/releases/latest/download/patchbay-quadlet.tar.gz \
  | tar -xz -C ~/.config/containers/systemd
systemctl --user daemon-reload
systemctl --user start patchbay
loginctl enable-linger "$USER"      # once, so the stack runs after you log out
journalctl --user -u patchbay       # or: podman logs patchbay
```

That is 7 commands, against 4 on Docker. The log shows the same setup code,
and setup continues in the browser. A rootful install uses
`/etc/containers/systemd/`, drops `--user`, and skips `loginctl`. Each piece of the Docker path has a match:

| Docker path | Podman path |
|---|---|
| `compose.yaml`, which you never edit | A release-asset bundle of unit files, which you never edit, except the `Image=` line that going back sets (see Go back) |
| `compose.override.yaml` | On Podman 5.0 and later, drop-ins such as `patchbay.container.d/local.conf`, which survive an upgrade. On 4.9, which has no drop-ins, a full copy of the unit in a directory that Quadlet reads before the install's (see below) |
| `.env` | The same `.env`, read through `EnvironmentFile=` |
| `PATCHBAY_VERSION` to go back | An edit of the `Image=` line of patchbay's three units, which the next upgrade replaces (see Go back) |
| `PATCHBAY_PORT` and `PATCHBAY_DATA` | A drop-in (5.0 and later) or a full copy of the unit (4.9) that overrides `PublishPort=` or `Volume=`, because Quadlet doesn't substitute variables |

The stated minimum is Podman 4.9, which has no drop-ins: they arrive in
Podman 5.0. On 4.9 an override is a full copy of the unit, and the first file
of a name wins, so the copy goes in a directory that Quadlet reads before the
one that holds the install. A rootless install that needs overrides extracts
the bundle into `/etc/containers/systemd/users/$(id -u)` (once, as root) and
keeps its copies in `~/.config/containers/systemd/`. A rootful install that
needs overrides extracts the bundle into `/usr/share/containers/systemd/` and
keeps its copies in `/etc/containers/systemd/`. A copy doesn't change with an
upgrade, so an upgrade notes that you compare it with the new unit. The bundle doesn't use
`AutoUpdate=registry`, because images that are pinned to a release don't
move. CI boots the bundle rootless on Podman 4.9 for every release. A rootful
install and Podman 5 have no automatic test yet (#346).

### Upgrade

An upgrade is one line:

```sh
docker compose pull && docker compose up -d
```

The new image then does the following by itself:

1. Reads the release that last migrated the database, and refuses a move
   that ADR-0006 doesn't support. It names the release to install instead.
2. Takes a consistent backup into `/data/backups`, and keeps the last three and
   the newest from before a minor upgrade.
3. Migrates. If the migration fails, it restores the backup and exits with
   the reason.
4. Fixes file modes.
5. After the first poll, shows on **Ops** what the upgrade changed in the
   model, and the items to review for the releases that you crossed.

The engines move in the same pull, to the versions that CI tested with that
release. To hold a version, set `PATCHBAY_VERSION` in `.env`, and
`PATCHBAY_ENGINES` too to hold the engines. **Ops** shows
when a newer release exists, and the line to run.

On Podman, an upgrade is five commands. The checks run in the image, so
they work the same way. Remove the old units first, because a later release
can drop one:

```sh
curl -fsSLO https://github.com/dsmorgan/patchbay/releases/latest/download/patchbay-quadlet.tar.gz
rm -f ~/.config/containers/systemd/patchbay*.container ~/.config/containers/systemd/patchbay*.volume ~/.config/containers/systemd/patchbay*.network
tar -xz -C ~/.config/containers/systemd -f patchbay-quadlet.tar.gz
systemctl --user daemon-reload
systemctl --user restart patchbay
```

### Go back

The way back is the backup that the upgrade took (ADR-0006). patchbay keeps the
last three and the newest from before a minor upgrade. Set `PATCHBAY_VERSION` to
the release that you had, and run `docker compose up -d`. It refuses the newer
database, and its log gives the commands, which name the backup:

```sh
docker compose stop patchbay poller
docker compose run --rm patchbay patchbay restore /data/backups/pre-upgrade-<from>-to-<to>-<time>.db
docker compose up -d
```

On Podman, the `Image=` line of the `patchbay`, `patchbay-poller`, and
`patchbay-init` units takes the place of `PATCHBAY_VERSION`, and the engines'
units keep the newer release, as on Docker. Restore the backup from before the
upgrade by its name, then set the earlier image and start:

```sh
systemctl --user stop patchbay
podman run --rm -v patchbay-data:/data ghcr.io/dsmorgan/patchbay:<newer release> patchbay restore /data/backups/pre-upgrade-<from>-to-<to>-<time>.db
for unit in patchbay patchbay-poller patchbay-init; do
  sed -i "s#^Image=ghcr.io/dsmorgan/patchbay:.*#Image=ghcr.io/dsmorgan/patchbay:<earlier release>#" ~/.config/containers/systemd/$unit.container
done
systemctl --user daemon-reload
for unit in patchbay patchbay-poller patchbay-init; do
  echo "$unit: $(systemctl --user cat $unit | grep -o 'ghcr.io/dsmorgan/patchbay:[^ ]*' | sort -u)"
done
systemctl --user start patchbay
```

The check before the start shows each unit's image, so a copy or a drop-in
that still sets the newer one shows before it can migrate the restored
database again. The next upgrade replaces the units, which ends the go back. CI runs these
commands after an upgrade from the previous release's bundle, and checks the
engines and a poll afterward (#504).

### Back up, restore, and remove

- **Back up:** nothing to run. **Settings** shows the schedule, the last
  backup, and a download.
- **Restore on a new host:** run the quick start, and select
  **Restore from a backup** on the setup page. Upload the backup and the key
  file. patchbay then adds your devices to the new engines.
- **Remove:** `docker compose down -v` leaves nothing but the directory.

### Troubleshoot

Each level needs less of patchbay to work than the one before it:

1. **In patchbay:** the engine cards on **Ops > Status** show each engine by
   role, with its version, its last successful work, and its errors.
2. **Logs:** `docker compose logs monitor`.
3. **The monitoring engine's UI on localhost:**
   `docker compose --profile debug up -d debug-proxy` publishes it on
   `127.0.0.1` of the Docker host, behind a password that each start makes,
   and `docker compose rm -sf debug-proxy` closes it. The Podman bundle has
   no debug proxy.
4. **Engine shell:** `docker compose exec monitor sh`.

### Move an existing install

**Status:** done and removed. The one known install from before the stack
file moved by hand, so 0.42.0 removed `patchbay stack check`, the migration
guide, the earlier compose files, and the CI job that rehearsed the move
(#441). What follows is the plan as written.

`patchbay.db` and `patchbay.key` stay where they are, and the first start on
the new image takes its backup before it changes anything.

| Layout today | What you add to `.env` |
|---|---|
| patchbay alone (`docker-compose.example.yml`), with LibreNMS and Oxidized elsewhere | `PATCHBAY_DATA=./data`. Use `compose.app.yaml`, which has only the two patchbay services |
| The public stack (`docker-compose.stack.yml`) | `PATCHBAY_DATA=./data` and `PATCHBAY_CONFIGS=./oxidized` |
| A customized install, with its own paths, port, pinned tag, or limits | The same two lines with its paths, plus `PATCHBAY_PORT` and `PATCHBAY_SHARE` as needed. Limits move to `compose.override.yaml` |

`patchbay stack check` reads the old compose file's resolved configuration
(`docker compose config --format json`), and prints the `.env` lines, a
`compose.override.yaml` for what the stack file doesn't cover, and what stops
the move. For the public stack, the move is then these commands. Run them once,
from the directory that holds the stack, so that Compose reuses the volumes:

```sh
docker compose -f docker-compose.stack.yml exec patchbay patchbay backup /data/backups/
curl -fsSLO https://github.com/dsmorgan/patchbay/releases/latest/download/compose.yaml
printf '\nPATCHBAY_DATA=./data\nPATCHBAY_CONFIGS=./oxidized\n' >> .env
docker compose pull                                # else a cached `latest` is the old release
docker compose -f docker-compose.stack.yml down    # removes containers, keeps volumes and files
docker compose up -d
```

The migration guide added the checks that make this safe for
data: the volume names, the database password, and the LibreNMS version, plus
copies of the volumes and the way back.

Saved addresses such as `http://librenms:8000` still resolve through network
aliases, `data/.env` is still read, and an existing install keeps its
sign-in mode, including `none`. Two things change for you: ports 8000 and
8888 are no longer published, and service names in your own scripts change.
For example, `patchbay-poller` becomes `poller`.

## Architecture

Every connection to your network starts inside the stack, and the plan keeps
each one: the same protocol, to the same device, from the same address. What
changes is which container makes the connection, what the host publishes,
and where credentials live. The
[slide deck](https://dsmorgan.github.io/patchbay/plan/install-lifecycle.html#architecture)
draws the three states with one layout:

- **Today** is release 0.34.0, as `docker-compose.stack.yml` runs it. Seven
  containers share one Compose network, and the host publishes three ports.
  A browser, an MCP client, and an uptime monitor reach patchbay on port
  8113. A browser reaches the LibreNMS UI on port 8000, where you create the
  admin account, add devices, and generate patchbay's token. A shell on the
  host reaches Oxidized's web API, which has no authentication, on
  `127.0.0.1:8888`. No monitored device connects in.
- **The target** comes after phases 1 to 4. The same seven containers have
  role names, one port is published with sign-in on, and patchbay sets up
  its engines.
- **The north star** comes after phases 5 and 6. Two containers remain, from
  one image, and the poller makes every connection itself.

| | Today | Target | North star |
|---|---|---|---|
| Containers | 7 | 7, with role names | 2 |
| Published ports | 8113 and 8000 on every interface, and 8888 on the loopback address | 8113. The monitoring engine's UI opens on the loopback address through `debug-proxy`, only while you troubleshoot | 8113 |
| Sign-in | Off by default | On from setup | Same as the target |
| Images | 5: 1 from ghcr.io and 4 from Docker Hub. 3 use the `latest` tag | 5: `patchbay`, `patchbay-monitor`, and `patchbay-config-backup` from ghcr.io, with engine versions pinned to the release, and 2 from Docker Hub | 1 from ghcr.io |
| Switches and routers: monitoring | SNMP and ping from the LibreNMS dispatcher. You add each device in the LibreNMS UI | The same connection. patchbay adds the device and its SNMP credential through the engine's API | The same connection, from patchbay's poller |
| Switches and routers: config backup | SSH from Oxidized, with a login in a file that you write | The same connection. patchbay writes the device list and the login into a shared volume | The same connection, from patchbay's poller, with a list of allowed read commands. patchbay keeps raw config text encrypted with the key file, and shows a redacted view |
| Firewall, wireless controller, hypervisor manager, and IPAM | The poller reads each API over HTTPS. The dispatcher also polls the firewall over SNMP | Same | The poller makes every connection |
| Alert receivers | The poller sends webhooks after each poll | Same | Same |
| Off-host snapshots | A mount that you add to two services, and a variable in `data/.env` | The stack file has the mount. `PATCHBAY_SHARE` names your folder, and a switch on **Settings** turns delivery on | Same as the target |
| MCP client | `/mcp` on port 8113, with a token from the env file | The same endpoint. You create the token on **Settings** | Same as the target |
| Uptime monitor | `/healthz` on port 8113, with no sign-in in any mode | Same | Same |
| Update check | None | patchbay reads one public URL a day, and sends nothing about the install. A setting turns the check off | Same as the target |
| Database and cache | On the same network as everything else | On an internal network with no route in or out | Gone |
| Credentials | Four places: `data/.env` or the database, LibreNMS's database, `./.env`, and `oxidized/config` in clear text | Encrypted in `patchbay.db` with the key file. The engines hold copies that patchbay writes | Encrypted in `patchbay.db` with the key file. No copies |

patchbay still never writes to a network device. Its new writes go to two
things that the stack runs for it: the monitoring engine's API, and the
config backup engine's files. [ADR-0007](../adr/0007-managed-engines.md)
sets that boundary:

- **Engines that the stack runs for patchbay:** patchbay may create, change,
  and remove any device, credential, and setting there, including devices
  added by hand.
- **Engines that you run yourself:** read-only, apart from the existing pin
  of LibreNMS devices to their DNS addresses and the rediscovery request.
- **Network devices:** never. A native collector runs only the read commands
  on a list for each platform.

Some of this isn't verified yet:

- **The engines' own connections.** SNMP, ping, and SSH come from the stack
  file and the deployment guide, because patchbay's code makes none of them.
  This plan didn't inspect the engine images for other traffic, such as a
  version check.
- **The north star.** It depends on two spikes: SSH to old switches that
  need legacy key exchange, and ping from a container that has no
  capabilities.
- **The source address.** "From the same address" holds with Docker's
  default bridge networking. With host or macvlan networking, devices can
  see a different address when the collector moves to another container.
- **Old Docker engines.**
  [Docker Engine 28](https://docs.docker.com/engine/release-notes/28/)
  closed two gaps through which a host on the same network segment could
  reach a port that was published on a loopback address, or a container port
  that wasn't published at all. Some NAS vendors ship older engines, so the
  design relies on the internal network, and on no listener for the config
  backup engine.

## Decisions

The maintainer made these nine decisions on December 12, 2026.

1. **patchbay may hold device credentials, and write to the engines that it
   runs.** It may hold SNMP and device login credentials, under a new
   ADR-0007, "Managed engines", that keeps network devices read-only. This
   decision commits the project to ADR-0007 in phase 3, before the first new
   write, and to one entry for each new write on the list that
   `tests/test_read_only.py` checks.
2. **Sign-in is on by default for a new install.** You set the first
   password in the browser, with a setup code from the container log. An
   install that already has a database keeps its sign-in mode. This decision
   commits the project to an amendment to
   [ADR-0005](../adr/0005-settings.md) in phase 2: the password hash can
   live in the database, the env file still wins, and the UI can never turn
   sign-in off.
3. **The project publishes its own engine images,** `patchbay-monitor` and
   `patchbay-config-backup`. Each is the upstream image at a pinned version,
   plus a short startup script, with the same tags as patchbay. This
   decision commits the project to two more images in every release, a CI
   job that runs the whole stack for every release and every engine update,
   and a patch release when an engine needs a security update.
4. **Phases 1 to 4 land before 1.0, and so does phase 2b.** Phases 1, 2, and
   2b define what 1.0 promises to keep: the stack file, the unit bundle, and
   the upgrade checks. The unit bundle's names and keys are frozen like the
   service names, and its minimum is Podman 4.9, where an override is a full
   copy of a unit and drop-ins come with 5.0 ([ADR-0006's second amendment](../adr/0006-upgrades.md#amendment-2026-12-13-the-podman-unit-bundle-issue-347)). Phases 3 and 4 change what patchbay is allowed to do,
   and 1.0 is the release to state that scope. This decision commits 1.0 to
   wait for all five. Phases 5 and 6 come after 1.0.
5. **Native config backup keeps raw config text, encrypted with the key
   file, plus a redacted view.** Today patchbay never stores Oxidized's
   config text, and with a redacted history only, the stack would lose its
   config backup when Oxidized leaves. This decision commits phase 5 to
   store config text encrypted, show it redacted, and import the git history
   that Oxidized kept.
6. **Services get role names, with aliases for the old names.** Services
   become `monitor`, `monitor-poller`, `monitor-db`, `monitor-cache`, and
   `config-backup`. Network aliases keep `librenms` and `oxidized`
   resolving, so saved addresses keep working. The cost is a one-time change
   to scripts that name services, and this decision commits the migration
   guide of phase 2 to list the names that change.
7. **patchbay stays two services, the web UI and the poller.** A poller
   crash then doesn't take the UI down, and the stack file hides the
   duplication behind a shared block.
8. **The update check runs by default,** once a day. It reads one public URL
   and sends nothing about the install. This decision commits phase 1 to a
   setting that turns the check off.
9. **The last setup screen shows the command that copies the key file, and
   asks you to confirm.** The UI has no download button for the key file,
   because a download would send the key over HTTP on installs without TLS.

## Open questions

Questions 10 and 11 needed evidence, not a decision. Both are answered.

10. **Which Compose version does a NAS bundle?** Answered by the first
    acceptance check of phase 2 ([#337]), run on a Synology NAS: Docker
    Compose 2.20.1 and Docker Engine 24.0. The stack file needs both, or
    later, and CI runs it on Compose 2.20.1 for every release.
11. **How do SNMP credentials rotate?** Answered by the spike in phase 4
    ([#354]): with a helper in the engine image. LibreNMS 26.x keeps SNMP
    credentials in a table of named secrets, encrypted with its own key, and
    each device points at one. Its API has no route for secrets, and a
    device's update fills only columns that hold no credential, so no API
    call changes the credential of a device that exists. Removing the device
    and adding it again would delete its graphs, ports, event log, and alert
    history at every rotation. The maintainer chose the helper on December
    13, 2026: patchbay writes a request with the new secret to the requests
    volume, and the engine's script updates the secret of each device that
    uses it, which keeps the history. It shipped in [#415], and **Settings**
    changes the secret of a credential that devices use.

## Phases

The roadmap has six phases and an optional Podman path, phase 2b. Each one
ships by itself.

| Phase | What you get | Size | Lands |
|---|---|---|---|
| 1. Safe upgrades in one line | Automatic backup, refusal of unsupported moves, and review items on **Ops**. No layout change | M to L | Before 1.0 |
| 2. One stack file | No env file, no `chown`, sign-in on by default, one published port, and engines pinned to the release | L | Before 1.0 |
| 2b. Podman with Quadlet | The same stack as systemd services on Podman. Docker installs don't change | M | Before 1.0 |
| 3. patchbay sets up its engines | No LibreNMS accounts or tokens to create, and stack health in patchbay | L | Before 1.0 |
| 4. Devices in patchbay | Devices and credentials on **Settings**, and a setup wizard. The install is 7 actions | L to XL | Before 1.0 |
| 5. Native config backup | Oxidized leaves the stack without operator action | L | After 1.0 |
| 6. Native SNMP collection | LibreNMS, MariaDB, and Redis leave the stack. Two containers remain | XL | After 1.0 |

Sizes are relative to work that this project has shipped:

- **S:** one pull request.
- **M:** a few pull requests, about the size of the pinning work
  ([#304](https://github.com/dsmorgan/patchbay/issues/304),
  [#307](https://github.com/dsmorgan/patchbay/issues/307), and
  [#309](https://github.com/dsmorgan/patchbay/issues/309)).
- **L:** a feature that takes several pull requests in parallel, about the
  size of the settings move
  ([#229](https://github.com/dsmorgan/patchbay/issues/229)).
- **XL:** several of those.

The following table shows what an operator does after each phase:

| After | Install from nothing | Routine upgrade | Published ports | Running containers |
|---|---|---|---|---|
| Today | 21 actions, 4 files edited by hand | 6 commands, plus a file edit if you pin a version | 3 | 7 |
| Phase 1 | 21 actions | One line | 3 | 7 |
| Phase 2 | 15 actions, 3 files | One line | 1 | 7 |
| Phase 3 | 12 actions, 3 files | One line | 1 | 7 |
| Phase 4 | 7 actions, no files | One line | 1 | 7 |
| Phase 5 | 7 actions | One line | 1 | 6 |
| Phase 6 | 7 actions | One line | 1 | 2 |

Phase 2b adds a Podman install of 7 commands, against 4 on Docker, and a
Podman upgrade of 5 commands.

Phases 1 and 2 touch different code and can overlap. Phase 2b needs phase
2's layout, and can overlap phases 3 and 4. Phase 3 needs phase 2's engine
images, phase 4 needs phase 3's service account, and phases 5 and 6 each
need phase 4's device list.

The lists that follow have the 47 follow-up items, each with a rough size.
Each phase has a tracking issue. Each item of phases 1 to 4 and 2b has an
issue in the [1.0 milestone](https://github.com/dsmorgan/patchbay/milestone/1).
The items of phases 5 and 6 are tasks in the tracking issues of those
phases, and they get issues of their own when the phases start.

### Phase 1: safe upgrades in one line (M to L)

Tracking issue: [#317].

Phase 1 changes no layout, so it helps every existing install at once. Two
of its issues also carry the items under "Before 1.0 ships" in
[ADR-0006](../adr/0006-upgrades.md): [#324] and [#332].

- Back up the database before a migration, and restore it if the migration
  fails (M, [#325])
- Record the release that last migrated the database, and refuse unsupported
  moves (M, [#324])
- Show upgrade notes as review items on **Ops** (M, [#326])
- Report what an upgrade changed in the model (M, [#327])
- `patchbay restore`: restore a backup with one command (S, [#328])
- Move the healthcheck and the wait for LibreNMS into the image (S, [#329])
- Fix file modes at startup instead of in upgrade notes (S, [#330])
- Show the running version and newer releases on **Ops**, with the command
  to run (S, [#331])
- Publish a major image tag from 1.0, and keep `latest` from crossing a
  major (S, [#332])

### Phase 2: one stack file (L)

Tracking issue: [#318].

Phase 2 builds the layout that 1.0 commits to. The revision that the 1.0.0
stack file ships freezes, not revision 1 ([ADR-0006's third
amendment](../adr/0006-upgrades.md#amendment-2026-12-15-what-freezes-issues-505-and-506)).

- Amend ADR-0005: the first password comes from a setup code, and new
  installs have sign-in on (S, [#333])
- Amend ADR-0006: the stack file and the engine images are part of the
  upgrade contract (S, [#334])
- First-run setup with a setup code, and `patchbay access` to set or reset
  the password (M, [#335])
- Ship `compose.yaml` and `compose.app.yaml` as release assets (M, [#337])
- Publish engine images pinned to each release (M, [#336])
- Test the whole stack in CI for every release and every engine update (M,
  [#338])
- Reach engine UIs on localhost through a debug profile (S, [#339])
- Create and revoke the MCP token on **Settings** (S, [#340])
- Scheduled backups with retention, and a download (M, [#341])
- Deliver snapshots to the share without an env variable (S, [#342])
- Migration guide and `patchbay stack check` for the three existing layouts
  (M, [#343]; removed in 0.42.0, #441)

### Phase 2b: Podman with Quadlet (M)

Tracking issue: [#319].

Phase 2b is mostly packaging, CI, and docs. It lands before 1.0, because 1.0
freezes the layout, and the unit bundle is part of the layout.

- Generate the unit bundle from the stack file template, and ship it as a
  release asset (M, [#344])
- CI: check the bundle against `docker compose config`: images, volumes,
  mounts, environment, port, and aliases (S, [#345])
- CI: boot the bundle rootless on a GitHub Ubuntu runner, read the setup
  code, and then upgrade from the previous release's bundle (M, [#346])
- Extend phase 2's ADR-0006 amendment to cover the unit bundle (S, [#347])
- Podman guide: install, upgrade, go back, rootful, and the minimum version
  (S, [#348])

### Phase 3: patchbay sets up its engines (L)

Tracking issue: [#320].

- [ADR-0007](../adr/0007-managed-engines.md): managed engines, and what patchbay may write to (S, [#349])
- Set up the monitoring engine on first start: service account, API token,
  and discovery interval (M, [#350])
- Use built-in engines without a source entry, and show them as managed on
  **Settings** (M, [#351])
- Stack health on **Ops**, and a support bundle (M, [#352])
- Rotate the engines' token and database password from **Ops** (S, [#353])

### Phase 4: devices in patchbay (L to XL)

Tracking issue: [#321].

- Devices and SNMP credentials on **Settings**, added to the monitoring
  engine through its API (L, [#354])
- Suggest LLDP neighbors that aren't monitored yet (M, [#355])
- Config backup logins on **Settings**, and a device list that patchbay
  writes for the engine (M, [#356])
- Read config history from the engine's repository, and turn off its web
  listener (M, [#357])
- Setup wizard: first device, neighbors, platform sources, and key file (M,
  [#358])
- Adopt devices from an existing LibreNMS (M, [#359]). Adoption from a
  hand-written `router.db` was removed again ([#470]): you add those devices
  and their logins on **Settings**, then switch the engine to patchbay's files
- Restore from a backup on the setup page (M, [#360])

### Phase 5: native config backup (L)

Tracking issue: [#322]. This phase comes after 1.0, so its items are tasks
in the tracking issue until the phase starts.

- Spike: collect configs over SSH from both reference switch families,
  legacy key exchange included (S)
- Native config backup collector with a list of allowed read commands for
  each platform (L)
- Store config text encrypted, and show it redacted (M)
- Import Oxidized's git history (M)
- Replace the config backup engine image with a placeholder, and drop the
  service in the next major (S)

### Phase 6: native SNMP collection (XL)

Tracking issue: [#323]. This phase comes after 1.0, so its items are tasks
in the tracking issue until the phase starts.

- Spike: walk IF-MIB, LLDP-MIB, and Q-BRIDGE-MIB on the reference
  switches (M)
- Native SNMP collector: inventory, ports, neighbors, MAC tables, and
  VLANs (XL)
- Rate history with rollups, and graphs that patchbay draws (L)
- Reachability checks without LibreNMS (M)
- Replace the monitoring engine images with placeholders, and drop them and
  their storage in the next major (S)

## Risks

| Risk | Mitigation |
|---|---|
| An engine changes an API or its startup. LibreNMS releases monthly, and it recently changed how it stores SNMP credentials | Engines are pinned to the release, and a CI job runs the whole stack. If the setup script can't work, the fallback is one documented `docker compose exec` command |
| Some NAS vendors ship old Docker engines, and the Compose version that Synology bundles isn't confirmed | The stack file uses only long-standing Compose features. The first acceptance check of phase 2 runs it on a Synology NAS |
| patchbay holds more credentials: SNMP, device logins, and an engine token that may edit devices | They are encrypted with the key file, and sign-in is on by default. Today the device login sits in clear text in `oxidized/config`, and so does the LibreNMS token in `data/.env` while sign-in is off |
| Sign-in on by default causes lockouts | `patchbay access set-password` from the host. The setup code appears in the log at every start until someone uses it |
| Phase 4 grows into a copy of the LibreNMS UI | It covers add, remove, and credentials. Everything else stays in the engine until a native collector replaces it |
| The project ships engine images, which adds license notices, registry storage, and slower security updates | The images add one script to an unchanged upstream image. Dependabot proposes updates, and a patch release carries them. `compose.override.yaml` can name a newer upstream image in an emergency |
| Containers with different users share a volume: 10001, 30000, 1000, and 999 | The volumes are private to the stack, and the files are readable inside them. The phase 3 spike confirms it |
| Named volumes are invisible to a NAS's folder backup | Snapshots go to the share, which is a folder that you choose. Backups stay in `/data/backups`, and `PATCHBAY_DATA` puts that folder where the NAS's backup sees it. A backup never goes to the share, because the share is meant for a sync client |
| MariaDB 10.11 reaches the end of its support in 2028 | Phase 6 removes it. If phase 6 is late, a major moves it, with a dump first |
| Native collectors support fewer devices than LibreNMS and Oxidized | An external LibreNMS or Oxidized stays a supported source |
| Native reachability checks need ping from a container that has no capabilities | The phase 6 spike confirms unprivileged ICMP sockets on an old Docker engine. The fallback is an SNMP reachability check |
| Two stack files diverge | CI generates both from one template and tests both |
| The Docker and Podman paths drift apart | CI generates the unit bundle from the stack file template, checks it against `docker compose config`, and boots it for every release |
| Rootless Podman maps container users into a subordinate uid range, and the stack runs as 10001, 30000, 1000, and 999 | Podman, like Docker, copies the image's ownership into a new named volume. The acceptance check of phase 2b boots the stack rootless with the default `--userns`, and confirms that each container writes its volumes |
| Quadlet needs Podman 4.4, its keys grew in later releases, and Debian 12 ships 4.3 | The stated minimum is Podman 4.9, which Ubuntu 24.04 and RHEL 9.4 ship. CI tests 4.9 on the Ubuntu runner, and the acceptance check runs once on a 5.x host. Older hosts use the Docker path |

<!-- Issue links for the phases. -->

[#317]: https://github.com/dsmorgan/patchbay/issues/317
[#318]: https://github.com/dsmorgan/patchbay/issues/318
[#319]: https://github.com/dsmorgan/patchbay/issues/319
[#320]: https://github.com/dsmorgan/patchbay/issues/320
[#321]: https://github.com/dsmorgan/patchbay/issues/321
[#322]: https://github.com/dsmorgan/patchbay/issues/322
[#323]: https://github.com/dsmorgan/patchbay/issues/323
[#324]: https://github.com/dsmorgan/patchbay/issues/324
[#325]: https://github.com/dsmorgan/patchbay/issues/325
[#326]: https://github.com/dsmorgan/patchbay/issues/326
[#327]: https://github.com/dsmorgan/patchbay/issues/327
[#328]: https://github.com/dsmorgan/patchbay/issues/328
[#329]: https://github.com/dsmorgan/patchbay/issues/329
[#330]: https://github.com/dsmorgan/patchbay/issues/330
[#331]: https://github.com/dsmorgan/patchbay/issues/331
[#332]: https://github.com/dsmorgan/patchbay/issues/332
[#333]: https://github.com/dsmorgan/patchbay/issues/333
[#334]: https://github.com/dsmorgan/patchbay/issues/334
[#335]: https://github.com/dsmorgan/patchbay/issues/335
[#336]: https://github.com/dsmorgan/patchbay/issues/336
[#337]: https://github.com/dsmorgan/patchbay/issues/337
[#338]: https://github.com/dsmorgan/patchbay/issues/338
[#339]: https://github.com/dsmorgan/patchbay/issues/339
[#340]: https://github.com/dsmorgan/patchbay/issues/340
[#341]: https://github.com/dsmorgan/patchbay/issues/341
[#342]: https://github.com/dsmorgan/patchbay/issues/342
[#343]: https://github.com/dsmorgan/patchbay/issues/343
[#344]: https://github.com/dsmorgan/patchbay/issues/344
[#345]: https://github.com/dsmorgan/patchbay/issues/345
[#346]: https://github.com/dsmorgan/patchbay/issues/346
[#347]: https://github.com/dsmorgan/patchbay/issues/347
[#348]: https://github.com/dsmorgan/patchbay/issues/348
[#349]: https://github.com/dsmorgan/patchbay/issues/349
[#350]: https://github.com/dsmorgan/patchbay/issues/350
[#351]: https://github.com/dsmorgan/patchbay/issues/351
[#352]: https://github.com/dsmorgan/patchbay/issues/352
[#353]: https://github.com/dsmorgan/patchbay/issues/353
[#354]: https://github.com/dsmorgan/patchbay/issues/354
[#355]: https://github.com/dsmorgan/patchbay/issues/355
[#356]: https://github.com/dsmorgan/patchbay/issues/356
[#357]: https://github.com/dsmorgan/patchbay/issues/357
[#358]: https://github.com/dsmorgan/patchbay/issues/358
[#359]: https://github.com/dsmorgan/patchbay/issues/359
[#470]: https://github.com/dsmorgan/patchbay/issues/470
[#360]: https://github.com/dsmorgan/patchbay/issues/360
[#415]: https://github.com/dsmorgan/patchbay/issues/415
