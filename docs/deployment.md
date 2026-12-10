# Deploying the full stack

patchbay is an aggregator: it renders what LibreNMS, Oxidized, and your
platform APIs already collect. If you run none of those yet, this guide
stands up the whole thing — data layer and patchbay — with
[docker-compose.stack.yml](../docker-compose.stack.yml). If you already run
LibreNMS or Oxidized, skip this and use the
[quick start](../README.md#quick-start), which runs patchbay alone against
your existing instances.

The stack is seven services: MariaDB and Redis (LibreNMS's storage), LibreNMS
and its dispatcher (SNMP polling, LLDP discovery, graphs), Oxidized (config
backup to git), and the patchbay web UI and poller. This guide covers wiring
them together; for operating LibreNMS and Oxidized themselves, see the
[LibreNMS docs](https://docs.librenms.org/) and
[Oxidized docs](https://github.com/ytti/oxidized).

## 1. Prepare the directory

```sh
curl -O https://raw.githubusercontent.com/dsmorgan/patchbay/main/docker-compose.stack.yml
curl -O https://raw.githubusercontent.com/dsmorgan/patchbay/main/.env.example
mkdir -p data oxidized
cp .env.example data/.env
sudo chown -R 10001:10001 data && sudo chmod 700 data && sudo chmod 600 data/.env   # patchbay runs as uid 10001, not root
printf 'TZ=UTC\nMYSQL_PASSWORD=%s\n' "$(openssl rand -hex 16)" > .env
```

Set `TZ` to your zone — it's not cosmetic. The daily snapshot and
LibreNMS's graphs both use the container's local time.

Two files are named `.env` and they never share keys: `./.env` configures
docker compose itself (`TZ`, `MYSQL_PASSWORD`); `./data/.env` holds patchbay's
startup configuration, read inside the container, and its data sources while
sign-in is off.

## 2. Configure Oxidized

Oxidized needs two files in `./oxidized/` before it can back up configs: a
`config` naming your credentials and device models, and a `router.db` listing
devices. A minimal `config` that works with this stack:

```yaml
username: backup-user
password: backup-pass
model: junos                # default; router.db overrides per device
interval: 3600
rest: 0.0.0.0:8888          # patchbay reads config history over this API
input:
  default: ssh
output:
  default: git
  git:
    user: oxidized
    email: oxidized@example.net
    repo: "/home/oxidized/.config/oxidized/repo/configs.git"
source:
  default: csv
  csv:
    file: "/home/oxidized/.config/oxidized/router.db"
    delimiter: !!str ":"
    map:
      name: 0
      ip: 1
      model: 2
```

And a `router.db` of `name:ip:model` lines listing your real devices:

```
core-switch:192.168.1.2:powerconnect
edge-switch:192.168.1.3:ios
```

Two behaviors to know about, both verified against the current image:

- **Oxidized exits if no line yields a usable device** (`source returns no
  usable nodes`), and a name that doesn't resolve is skipped — so
  placeholder entries copied verbatim crash-loop the container. List real
  devices, and the `ip` column means the name doesn't need DNS.
- It logs that `rest:` is deprecated in favor of `extensions.oxidized-web`.
  Harmless — the API patchbay reads serves the same either way.

Use read-only device accounts — the git repo in `oxidized/repo/` is your
config history and the one thing in this stack that cannot be regenerated,
so back it up.

## 3. Start the stack

```sh
docker compose -f docker-compose.stack.yml up -d
```

First boot takes a few minutes while LibreNMS initializes its database. The
patchbay poller waits for it (up to five minutes, then polls without it), so
early `[fail]` lines for sources you haven't configured yet are expected, not
broken.

## 4. Set up LibreNMS and onboard devices

1. Open http://localhost:8000 and create the admin account.
2. Add your switches, firewall, and other SNMP-speaking devices (**Devices →
   Add Device**, or `lnms device:add` in the container). SNMPv3 where the
   gear supports it.
3. Enable LLDP (or CDP) on your switches — neighbor discovery is where the
   topology map's strongest evidence comes from.
4. Create a user for patchbay with the **Global Read** role. Sign in as
   that user and generate an API token at
   http://localhost:8000/api-access. Don't mint patchbay's token from the
   admin account: patchbay only reads.

Give LibreNMS two poll cycles (about 10 minutes) before judging the results;
port graphs and LLDP links populate on its schedule, not patchbay's.

## 5. Point patchbay at the containers

patchbay needs an address for each source, and a credential for most. Where you enter
them depends on whether people sign in to patchbay:

- **With sign-in on,** add LibreNMS and Oxidized under **Data sources** on **Settings**,
  with the addresses below, and use **Test connection**. To turn sign-in on first, see
  [Authentication](configuration.md#authentication).
- **With sign-in off,** which is the default, set them in `data/.env`.

In `data/.env` (`sudoedit data/.env`; the file is private to uid 10001), find the three lines (they ship commented out), uncomment
them, and set — edit in place rather than adding new lines, because on a
duplicate key the *last* occurrence silently wins:

```
LIBRENMS_URL=http://librenms:8000
LIBRENMS_TOKEN=<the token from step 4>
OXIDIZED_URL=http://oxidized:8888
```

Use the **service names**, not `localhost` or the host's LAN name. patchbay
runs on the same compose network, where `librenms` and `oxidized` resolve
directly — while a port published on the host's own address is typically
unreachable from inside a container, and fails as `Connection refused` one
poll later.

Add whichever platform APIs you run — UniFi, OPNsense, vSphere, phpIPAM — the
same way; those are real hosts on your LAN, so they keep their real names.
[configuration.md](configuration.md#data-sources) has every source's variables, and
nothing is required: patchbay polls only the sources you set up. It uses the new
values from the next poll.

If you turn on sign-in later, patchbay moves these sources to its database, and you
edit them on **Settings** from then on.

## 6. Verify

```sh
docker compose -f docker-compose.stack.yml logs -f patchbay-poller
```

Every configured source should report `[ok]`. If LibreNMS reports `401`, the
token is wrong; `Connection refused` means a URL still points at the host
instead of the service name. If sign-in is on, **Test connection** on **Settings**
checks one source at a time. Or run the same check from inside the container:

```sh
docker compose -f docker-compose.stack.yml exec patchbay-poller python -c "
from patchbay.config import load_settings
import httpx
s = load_settings()
r = httpx.get(f'{s.librenms_url}/api/v0/devices',
              headers={'X-Auth-Token': s.librenms_token or ''}, timeout=5)
print(s.librenms_url, '->', r.status_code)"
```

Open http://localhost:8113 — the dashboard lists every device, and the
topology map draws what the first poll saw. Declare what no protocol can
discover (cables to dumb devices, patch panels, internet connections) on the
**Settings** page as you go; the [README](../README.md#operator-declarations)
lists what you can add. To load them all from a file instead, see
[The settings file](configuration.md#the-settings-file).

If you leave sign-in off (`PATCHBAY_AUTH=none`), also set
`PATCHBAY_ALLOWED_HOSTS` in `data/.env` to the names you open patchbay by,
for example `PATCHBAY_ALLOWED_HOSTS=patchbay.example.net`, and restart the
`patchbay` service. Otherwise a malicious web page can reach the UI through
your browser, and `/ops` shows a warning saying so.
[configuration.md](configuration.md#allowed-hosts) covers reverse proxies.

## 7. Verify snapshot delivery

A snapshot earns its keep only when it sits somewhere the tool host's
failure can't reach. Setting `PATCHBAY_SNAPSHOT_DELIVER_DIR` is half of that.
The other half is proving that the copy arrives and that you can open it with
the stack down. Do this once at install and again after any change to the
share or the sync.

1. Mount the off-host share into **both** patchbay services (the nightly
   snapshot runs in the poller, the on-demand one in the web UI), then name
   it in `data/.env` by the path the container sees:

   ```yaml
   volumes:
     - ./data:/data
     - /mnt/offsite:/offsite       # NAS share, cloud-synced folder, …
   ```

   ```
   PATCHBAY_SNAPSHOT_DELIVER_DIR=/offsite/patchbay
   ```

   Restart `patchbay` so the web UI rereads the file. Then, for a snapshot
   every night, set **Daily snapshot at** on **Settings**, for example to 03:30.

2. Trigger a snapshot now instead of waiting for the nightly run: click
   **snapshot now** on `/snapshots`, or run
   `docker compose -f docker-compose.stack.yml exec patchbay patchbay snapshot`.
   Success ends with `delivered to <dir>` (the CLI prints `-> <dir>`). A
   `written locally, delivery failed` line names the cause, usually a mount
   that isn't there or a directory the container can't write. The local
   snapshot exists either way.

3. Look at the share from another machine, not from inside the container.
   Expect `patchbay-latest.html` at the top and a timestamped copy in the
   folder for this year, as in [Snapshot layout](#snapshot-layout), and no
   `.part` file: each copy lands under a temporary name and is renamed, so
   a lingering `.part` is an interrupted copy.

4. If a sync client carries the share onward, wait for it to report the
   file and confirm the cloud copy too. Sync is the step this check exists
   for: a share that received the file is not yet a copy that survives the
   site.

5. Prove the done-when. Stop the stack with
   `docker compose -f docker-compose.stack.yml down`, open the off-host
   `patchbay-latest.html` in a browser, and check that the map, a device
   page, and a port's detail all render. Then `up -d`.

Repeat step 3 the morning after the first scheduled run. The nightly path
is the poller's, with its own mount and its own `TZ`, so a working
on-demand snapshot doesn't prove it.

### Snapshot layout

The snapshot directory and the delivery directory share one layout. Each
timestamped snapshot, nightly, on-demand, or alert, sits in a folder named
for the year in its file name. `patchbay-latest.html` stays at the top, so
anything that points at it keeps working:

```
snapshots/
  patchbay-latest.html
  2026/
    patchbay-20261206-033000.html
    patchbay-20261206-141502-alert.html
  2027/
    patchbay-20270101-033000.html
```

The year comes from the file name, which is in local time (`TZ`), so the
snapshot from 23:59 on 31 December goes in that year's folder. Pruning
judges every year folder as one set, and removes a folder it leaves empty.
`/snapshots` lists all of them and keeps its links as
`/snapshots/<file name>`.

Earlier releases wrote every snapshot at the top level. The first
snapshot after you upgrade moves those files into their year folders, in
both directories, by renaming them, so the move is instant and keeps every
file. A file whose year folder already holds that name, and any file that
isn't a timestamped snapshot, stays where it is. A file that can't be moved,
such as one the share holds open, also stays, logs a warning, and is tried
again at the next snapshot; until then `/snapshots` and pruning still count
it.

A sync client that mirrors deletions sees the move as each file deleted and
added again. A sync target set never to delete keeps its old top-level
copies until you remove them by hand.

Let patchbay create the year folders. One that you create, or that a
`patchbay snapshot` run as root creates, must be writable by the uid the
services run as, or that year's snapshots fail. A year folder can't be a
symlink.

### Size the share for retention

Each snapshot prunes both the local directory and the share by **Snapshots to keep**
on **Settings**. The default settles at about
46 files per directory: 30 nightlies, the first of each of the last 12
months and 3 years, and the first snapshot ever taken. At about 5 MB each,
leave the share at least 250 MB. If your sync client keeps deleted files in
a trash or version history, pruned nightlies count against that quota too.
With **Take a snapshot on a critical alert** on, alert snapshots add up to
**Alert snapshots to keep** (10 by default) on top.

Check the tiers on `/snapshots`: each file shows the tier that keeps it, and
the page says how many it keeps. To change that, use **Snapshots to keep** on
**Settings**; see [Snapshot retention](configuration.md#snapshot-retention).

## 8. Notifications

patchbay tells you when something goes wrong through *transports*: webhooks
that you configure on **Alerts → Transports**. No environment variable is
involved. The database stores each transport, and the page is the only place
to edit it. Two presets ship:

| Preset | What patchbay sends | Use it for |
|---|---|---|
| `kuma` | `GET` to an Uptime Kuma push URL every poll: `status=down` while any active alert routed to it meets the route's minimum severity, `status=up` otherwise. A transport's own `transport-failing` alert never holds it down. | Paging. Kuma owns the notification providers (email, chat, phone push), and the monitor also goes down if the poller stops running. |
| `generic` | A JSON `POST` when an alert raises, reminds, or clears, and for each one-shot event | n8n, Home Assistant, or a script of your own |

A *route* is a transport plus a minimum severity. The first transport you
add becomes the default route for warnings and above, so one transport is
enough to start. You can pick another default or route an individual rule
elsewhere under **Routes** on the same tab. `slow-link` routes nowhere by
default: it stays on the attention list without paging anyone.

A route decides who hears an alert when it raises, escalates, or reminds.
The clear goes to every transport that got one of those, whatever the
alert's severity or the rule's route is by then, so a receiver never stays
firing after you change a route.

The `gateway-degraded` rule covers only the gateways that your firewall
monitors. **Overview** shows any other as "not monitored", with a gray dot:
patchbay can't tell whether it's up, so it raises no alert. To turn on
monitoring, edit the gateway in OPNsense (**System → Gateways →
Configuration**) or pfSense (**System → Routing → Gateways**) and clear
**Disable Gateway Monitoring**. OPNsense selects that checkbox by default on a
gateway you add.

If you mark a gateway as down in the firewall, **Overview** shows it as "forced
down", with a red dot. It raises no alert, because someone did that on purpose.
If monitoring is also off, pfSense doesn't report that the gateway is marked as
down, so it shows as "not monitored".

A transport URL is a credential: Kuma's push token is part of the path.
patchbay encrypts the URL in its database with [the key
file](configuration.md#the-key-file), shows only the scheme and host
after you save it, and keeps it out of logs, poll output, alert history,
and snapshots. To change a URL, paste a new one in the transport's edit
form; leaving the field empty keeps the stored URL.

### Repeat a notification while an alert stays active

By default, patchbay notifies when an alert raises, when it escalates to a
higher severity, and when it clears. To hear about an alert that stays active, open **Alerts → Rules** and
set **remind every (minutes, 0 = never)** on the rule. patchbay then sends
the notification again each time that many minutes pass since the last notification for that alert
(a raise, an escalation, or an earlier remind), until the alert clears. The default is 0, which never repeats. Event rules
(`config-changed`, `snapshot-failed`) have no field, because they fire once.

Reminds reach `generic` transports. A Kuma monitor needs none: patchbay
pushes its state on every poll, so it stays down for as long as an alert
holds it. A silenced alert sends no reminds. Reminds go out on a poll, so
an interval shorter than your poll interval sends one per poll.

### Set up an Uptime Kuma push monitor

1. In Uptime Kuma, click **Add New Monitor** and set **Monitor Type** to
   **Push**.
2. Set **Heartbeat Interval** to at least twice the poll cycle. The poller
   pushes once per cycle, and a cycle is the poll itself plus
   **Time between polls** on **Settings** (300 seconds by default), so `600`
   suits the default. A shorter interval reports the poller down between healthy
   pushes.
3. Attach the notification providers that should hear about patchbay's
   alerts, then save, and copy the **Push URL**. It looks like
   `https://kuma.example.com/api/push/<token>?status=up&msg=OK&ping=`.
   Paste it as Kuma shows it; patchbay replaces the `status` and `msg`
   parameters on each push.
4. In patchbay, open **Alerts → Transports → add a transport**. Enter a
   name, choose **Uptime Kuma push monitor**, paste the push URL, and click
   **add**.
5. Click **test**. The transport's last result reads `test: HTTP 200` and
   Kuma records a heartbeat whose message starts with `patchbay test:`. The
   test pushes the monitor's current state, so it never flips a down
   monitor up.

Kuma now shows patchbay's state on every poll. While the monitor is down,
its message names the alert count and the worst alert, with its severity,
rule, text, how long it has fired, and a link. For the link to be absolute,
set **link base** under **Routes** to the address your browser uses for
patchbay.

One Kuma monitor serves one route. To page on critical alerts and only log
warnings, add two push monitors as two transports, and route each rule, or
the default, to the transport that should hear it.

### When delivery fails

Every request times out after 5 seconds, and the transports together get at
most 20 seconds per poll, so a slow receiver delays the poll's exit, never
its data. A generic notification that fails waits for the next poll and is
sent then. Each attempt is recorded in **History** as `notified` or
`delivery_failed`. A disabled transport sends nothing, but it keeps what
is queued for it, along with the clears of alerts it heard about, and sends
them when you enable it again. After three consecutive failed polls, the transport
itself becomes a `sources` item on the attention list, showing its last
error, until a delivery succeeds. That item follows the default route like
any other rule. When the failing transport is the default, the attention
list still shows the item, and a Kuma monitor that stops receiving pushes
goes down on its own.

### Detect a stopped poller

Alerts are raised by the poller, so a stopped poller raises none, and a
Kuma push monitor only notices after its heartbeat interval lapses.
patchbay's web service answers `/healthz` for this case:

| Response | Meaning |
|---|---|
| `200 ok` | The last poll finished within three poll intervals (15 minutes by default). |
| `503 stale` | No poll has finished for longer than that. The poller is stopped, stuck, or can't reach the database. |

The body is only `ok` or `stale`, so the endpoint reveals nothing about your
network and needs no sign-in, whatever `PATCHBAY_AUTH` says. It still obeys
`PATCHBAY_ALLOWED_HOSTS`: a monitor must send a Host header on the
allowlist. The check reads the database and takes no write lock. A poll
that is writing doesn't make it fail: when the database is busy, it answers
from the last poll time it read.

A poll counts when it finishes, whether or not its sources answered, so
`/healthz` reports the poller's liveness and not your network's health. The
alerts cover the network. Before the first poll, the endpoint answers `200`
for three poll intervals after the web service starts, then `503`. An
instance with no sources configured never polls, so it turns `stale` after
that grace period.

To monitor it from Uptime Kuma:

1. Click **Add New Monitor** and set **Monitor Type** to **HTTP(s)**. To
   match the body instead of the status code, choose **HTTP(s) - Keyword**
   and set **Keyword** to `ok`.
2. Set **URL** to `http://<patchbay host>:8113/healthz`, or the address you
   give your browser, behind a reverse proxy.
3. Set **Heartbeat Interval** to 60 seconds, attach your notification
   providers, and save. Kuma treats a `503` as down.

The compose files also give the web service a healthcheck that requests
`/healthz` from inside the container every 60 seconds. `docker ps` then
shows `(unhealthy)` when polling stops. Compose only reports this and never
restarts the container for it, so a stale poller can't cause a restart loop.
To change how often patchbay polls, set **Time between polls** on
**Settings**. Both services use it without a restart.

## Keep monitoring through a DNS outage

LibreNMS resolves each device's hostname for every ping and SNMP check,
unless the device has an IP override (`overwrite_ip`). When your DNS server
sits behind the part of the network that failed, every name stops
resolving, LibreNMS marks every device down, and patchbay reports the whole
site down. patchbay's own sources resolve names the same way.

`patchbay pin-ips` pins monitoring to addresses, with phpIPAM as the source
of truth. It needs LibreNMS and phpIPAM set up as data sources. For each
LibreNMS device, it compares the address IPAM records for the device's
hostname with the address LibreNMS last resolved, the device's current
override, and what DNS answers now, and prints a plan:

| Action | Meaning |
|---|---|
| `ok` | The override matches IPAM, or LibreNMS monitors the device by address. |
| `set` | No override yet. IPAM's address is confirmed by DNS or by LibreNMS's last address. |
| `drift` | The override no longer matches IPAM, and DNS or LibreNMS's last address confirms IPAM's new address. |
| `conflict` | The sources disagree, or IPAM has several addresses for the name and nothing picks one. |
| `unconfirmed` | Only IPAM has an address: DNS has no answer and LibreNMS has none. |
| `no IPAM record` | IPAM has no address for the name. |

IPAM matches a full name, such as `sw1.example.net`, to the same name or to a
bare `sw1`, and a short name to every full name that starts with it. A full
name never matches one in another domain. The device lookups in DNS stop
after 3 seconds in all, and a name that doesn't resolve has no answer. The
command first reads LibreNMS and phpIPAM, though, so to run it during the
outage itself, their addresses on **Settings** must be IP addresses or their
names pinned as in [Pin the sources' names in Compose](#pin-the-sources-names-in-compose).
The DNS answer is the host's resolver, `/etc/hosts` and a container's
`extra_hosts` included.

Run the commands in the poller container, which has the data sources:

```sh
docker compose exec patchbay-poller patchbay pin-ips             # the plan; changes nothing
docker compose exec patchbay-poller patchbay pin-ips --device sw1 # one device
```

`--device` takes a full hostname, or a short name that only one device has.

### Set the overrides

`--apply` sets `overwrite_ip` through the LibreNMS API for each `set` and
`drift` row, and changes nothing else: no other field, and nothing on any
network device. A `conflict` or `unconfirmed` row is skipped and reported,
never guessed; fix IPAM or DNS, then run it again.

patchbay polls LibreNMS with a read-only token, and `--apply` never uses it.
Create a second token for a LibreNMS user that may edit devices (the
**Admin** role in a default install), and pass it to the command alone in
`PATCHBAY_LIBRENMS_WRITE_TOKEN`. patchbay reads it only from the command's
environment: never from the env file, which the web UI and poller read, and
never from the database. Without it, `--apply` refuses and sends nothing.

```sh
read -rs PATCHBAY_LIBRENMS_WRITE_TOKEN && export PATCHBAY_LIBRENMS_WRITE_TOKEN
docker compose exec -e PATCHBAY_LIBRENMS_WRITE_TOKEN patchbay-poller patchbay pin-ips --apply
unset PATCHBAY_LIBRENMS_WRITE_TOKEN
```

Only the command line runs `pin-ips`. The poller, the web UI, and the MCP
server never do. Like the **/ops** rediscovery request, it asks LibreNMS to
act and changes no network device.

### Pin the sources' names in Compose

patchbay resolves its sources' names, and Oxidized its devices' names, the
same way. `--extra-hosts` prints two Compose `extra_hosts:` blocks with
addresses from IPAM. Names that IPAM can't settle print as comments. Pinning
names this way, rather than writing addresses into the source settings,
keeps certificate checks working against certificates issued for the
hostname.

```sh
docker compose exec patchbay-poller patchbay pin-ips --extra-hosts
```

1. Paste the first block, the hostnames of patchbay's sources, under both
   patchbay services.
2. If you run the [stack](#1-prepare-the-directory), paste the second block,
   the hostnames of LibreNMS's devices, under the LibreNMS and Oxidized
   services. Never paste it under patchbay's: there a device's name would
   answer `pin-ips`'s own DNS lookup with IPAM's address, so `--apply` would
   take IPAM as confirmed by itself.
3. Run `docker compose up -d`.

### Check it on a schedule

`--check` prints the same plan and exits 1 on any `set`, `drift`,
`conflict`, or `unconfirmed` row, or a device with no IPAM record and no
override. `--compose FILE` also compares each `extra_hosts:` block in a
compose file with IPAM. Every entry that IPAM has a record for must match
it; one that IPAM doesn't know is listed, and doesn't fail the check. Each
service whose name starts with `patchbay` must pin every source's hostname,
and no LibreNMS device's. In a file without such a service, each source's
hostname must be in some block. `-` reads the file from standard input, so the
container doesn't need it mounted. The check reads block-style lists
(`HOST=IP` or `HOST:IP`) and maps; it reports an anchor or a one-line list
instead of guessing. The command exits 2 when LibreNMS or phpIPAM doesn't
answer.

To hear about drift from Uptime Kuma, add a **Push** monitor with a
**Heartbeat Interval** longer than the schedule, and push only when the
check passes. For example, every hour from cron on the Docker host:

```sh
0 * * * * cd /srv/patchbay && docker compose exec -T patchbay-poller patchbay pin-ips --check --compose - < docker-compose.yml > /dev/null 2>&1 && curl -fsS -m 10 'https://kuma.example.com/api/push/<token>?status=up&msg=pinned' > /dev/null
```

## Container user and upgrading

The image runs as an unprivileged user, uid/gid `10001`, and never changes
file ownership. A fresh named volume works as is. A bind-mounted `./data`
must be writable by the container's uid: the quickstart's
`sudo chown -R 10001:10001 data && sudo chmod 700 data && sudo chmod 600 data/.env` does that
for a new install, and a `./data`
from an earlier release (which ran as root, so `patchbay.db` and
`snapshots/` are root-owned) needs the same treatment. Without it the
container refuses to start and prints the fix.

**One-time step when upgrading** from a release that ran as root:

```sh
docker compose down
sudo chown -R 10001:10001 data
sudo chmod 700 data
sudo chmod 600 data/.env
docker compose pull && docker compose up -d
```

Use your compose file's `-f` flag where you need it. `data/.env` can hold
credentials, so it stays mode 600 and owned by 10001; edit it
with `sudoedit data/.env`. patchbay only reads that file: the settings
you save on **Settings** go to the database, so the file never needs to be writable
by the container.

**File modes.** patchbay creates everything it writes readable by its own
user alone: the key file, the database, and its `-wal` and `-shm` files are mode 600, and
the snapshot directory and its year folders are 700, with the snapshots
600. The database holds the session secret, the key that redacts config
history, and, encrypted, the credentials of your data sources and alert webhook
URLs. The key file decrypts them. A snapshot describes your network.
The copies in `PATCHBAY_SNAPSHOT_DELIVER_DIR` are 644, in folders patchbay
creates at 755, because a sync client often runs as another user, so point
a host-side job that reads snapshots at that directory. A `./data` from an
earlier release keeps the modes its files already have. Tighten them once,
from the folder that holds your data directory; the stack can keep running:

```sh
sudo find data -type d -exec chmod 700 {} \;
sudo find data -type f -exec chmod 600 {} \;
```

Keep `PATCHBAY_SNAPSHOT_DELIVER_DIR` outside `data`, on its own mount as in
[step 7](#7-verify-snapshot-delivery): with `data` at 700, a sync
client that runs as another user can't reach a directory inside it.

**Alternative: run as your own user.** To keep `./data` owned by you, set
`user:` on both patchbay services (web and poller) to your uid:gid, and
re-own the files the old image created as root:

```sh
docker compose down
sudo chown -R "$(id -u):$(id -g)" data
chmod 700 data
chmod 600 data/.env
```

```yaml
    user: "1000:1000"      # the output of: id -u; id -g
```

For a new install the `chown` is unnecessary when `user:` matches the
owner of the `data` you just created.

`user: "0:0"` keeps the old behavior of running as root, so nothing needs
re-owning. It also drops the hardening: a code-execution bug in the web UI
then runs as root in the container, and `docker compose exec` creates
root-owned files. Use it as a stopgap, not a destination. The compose
examples drop every Linux capability (`cap_drop: [ALL]`), so root in the
container can write only files root owns; with `user: "0:0"`, keep `./data`
root-owned, as an install from a root-run release already is.

**Rootless Docker and Podman.** The container's root maps to your host
user, so `user: "0:0"` is the right setting there: files in `./data` stay
owned by you and the process has no real privilege on the host. The
default 10001 maps to a subordinate uid you cannot edit without
`podman unshare`.

**Synology and other hosts with ACLs.** On a Synology share, `ls -ld`
shows a `+` after the mode: an ACL decides access, and it grants only DSM
users, so uid 10001 can't write even after the `chown`. The startup error
says so when the owner already matches. Remove the ACL, then set plain
modes (run from the folder that holds your data directory, stack stopped):

```sh
sudo find data -exec synoacltool -del {} \;    # other hosts: sudo setfacl -bR data
sudo chown -R 10001:10001 data
sudo find data -type d -exec chmod 700 {} \;
sudo find data -type f -exec chmod 600 {} \;
```

Files the container creates afterward inherit no ACL. A host-side job that
reads the snapshots, such as an off-host push, must then run as root or as
uid 10001.

**Other mounts.** Anything else you mount into the patchbay services must be
writable by the same uid: a custom `PATCHBAY_SNAPSHOT_DIR`, and the off-host
snapshot share of [step 7](#7-verify-snapshot-delivery). If delivery fails
with `Permission denied` after an upgrade, `chown` the share to that uid or
loosen its mode. The startup check covers `/data` and the snapshot
directory only. It finds a custom `PATCHBAY_SNAPSHOT_DIR` only when the
container's environment sets it, such as through `environment:` in compose.
A value set only in `data/.env` isn't checked at startup, so make sure the
container's uid can write that directory.

The stack publishes Oxidized's REST port on `127.0.0.1:8888` only, for
debugging from the host. patchbay never needs it (it uses
`http://oxidized:8888` on the compose network), and oxidized-web has no
authentication, so keep it off other interfaces. An upgrade that changes
this recreates the `oxidized` container; if you reached its API from another
machine, put an authenticating reverse proxy in front or use an SSH tunnel
to the host.

## Back up and restore

`./data/patchbay.db` holds state that nothing can regenerate: your settings,
such as data sources, aliases, and cables, notification webhook URLs, silences, alert rules, the key that redacts config
history, and the history itself. The next poll rebuilds the device model, but
not these. Back the file up with `patchbay backup`, not with `cp`: while the
poller writes, a plain copy can capture a half-finished transaction, but
`backup` uses SQLite's backup API and always produces a consistent database.

**The backup file contains secrets,** such as the key that signs sessions. The
credentials of your data sources and the webhook URLs in it are encrypted, and the key
for them is in another file, which you [back up separately](#back-up-the-key-file). Treat
the backup like `data/.env`. `patchbay
backup` creates it with mode 600 and refuses to write inside
`PATCHBAY_SNAPSHOT_DELIVER_DIR`, because the off-host share is meant to be
read by a sync client. Encrypt a backup before it leaves your control.

### Back up

Run the command inside the container. It runs as uid 10001, the owner of
`/data`, and the stack keeps running:

```sh
docker compose -f docker-compose.stack.yml exec patchbay \
  patchbay backup /data/backups/patchbay-$(date +%F).db
```

The command creates `/data/backups` (mode 700) if needed, prints the path and
size, and exits non-zero on failure. Pass a directory instead of a file to get
a timestamped name, and `--force` to overwrite an existing file.

On the host, the file appears at `data/backups/` owned by 10001 with mode 600,
so copy it with `sudo`. The `cp` keeps mode 600, which keeps the copy private,
and the `chown` makes it yours to read:

```sh
sudo cp data/backups/patchbay-2026-01-01.db /safe/place/
sudo chown "$USER" /safe/place/patchbay-2026-01-01.db
```

To keep a readable copy of the settings alone, use
[`patchbay settings export`](configuration.md#import-and-export-from-the-command-line).

A backup of `patchbay.db` doesn't cover everything. Also back up
[the key file](#back-up-the-key-file), `data/.env` (sign-in, and your data sources while
sign-in is off), and `oxidized/repo/` (device config
history), per [Where the state lives](#where-the-state-lives).

To schedule backups, run `exec` from the host's cron or a systemd timer and
prune old files yourself. Give it the directory form, which supplies the
timestamped name. A `%` has a special meaning in a crontab, so the dated
filename above doesn't work there:

```sh
0 4 * * * docker compose -f /srv/patchbay/docker-compose.stack.yml exec -T patchbay patchbay backup /data/backups/
```

A trailing slash makes `backup` treat the path as a directory and create it
if needed. Use `-T` because cron has no terminal.

If you use `docker-compose.example.yml` (patchbay alone), drop the `-f ...`
flag from the commands in this section; run them from the directory that holds
the compose file.

### Back up the key file

`data/patchbay.key` decrypts the credentials and webhook URLs in the database.
`patchbay backup` doesn't copy it. Copy it once, after the first start:

```sh
sudo install -m 600 -o "$USER" data/patchbay.key /another/safe/place/
```

Keep the copy away from the database backups, for example in a password manager: someone
who has both can read every credential. A job that copies the whole `data` folder copies
both, so leave the key file out of it. patchbay never changes the file. If you lose it and
patchbay creates a new one, copy the new one.

Without the key file, a backup still restores everything else, and you enter the
credentials and webhook URLs again.

Backups, disk snapshots, and copies of `data` from before 0.30.0 hold the webhook URLs as
plain text. Delete them when you no longer need them, or replace the URLs.

### Restore

These steps assume the bind-mounted `./data` of the quickstart. Stop **both**
patchbay services first, so nothing holds the database open:

```sh
docker compose -f docker-compose.stack.yml stop patchbay patchbay-poller
sudo cp /safe/place/patchbay-2026-01-01.db data/patchbay.db
sudo rm -f data/patchbay.db-wal data/patchbay.db-shm data/patchbay.db-journal
sudo chown 10001:10001 data/patchbay.db
sudo chmod 600 data/patchbay.db
docker compose -f docker-compose.stack.yml start patchbay patchbay-poller
```

Removing the `-wal`, `-shm`, and `-journal` files matters: a leftover one
from the replaced database can corrupt the restored file. If you run
as your own user instead of 10001, use that uid in the `chown`
([Container user](#container-user-and-upgrading)).

If `data/patchbay.key` isn't the file that patchbay used when you made the backup, as on a
new host, restore your copy of it before you start the services:

```sh
sudo install -m 600 -o 10001 -g 10001 /another/safe/place/patchbay.key data/patchbay.key
```

After the start, **Settings** lists any credential or webhook URL that patchbay can't
read. See [The key file](configuration.md#the-key-file).

If the backup is from a release before 0.30.0, patchbay imports the settings
again when it starts: from a settings file if there is one, the env file, and what
you had saved on **Ops** when you made the backup. If you've deleted the old lines
from the env file, first save your current settings with
`patchbay settings export /data/settings.toml`, before you stop the services. That file has
no credentials: set their variables in the env file for the first start, or enter them
on **Settings** afterward.

Open `/ops`. The next poll refreshes the device model, so the restored
database is only as old as its backup for the state that polling can't
rebuild.

## Upgrade

1. Back up the database, as in [Back up](#back-up), and keep a copy of `data/.env`
   with it. If the running image predates
   `patchbay backup` (0.22.0 and earlier), stop both services and copy the
   file instead, keeping its mode:

   ```sh
   docker compose -f docker-compose.stack.yml stop patchbay patchbay-poller
   sudo cp -p data/patchbay.db /safe/place/patchbay-before-upgrade.db
   ```

   Restart them with `up -d` in step 3.
1. Read the **Upgrade notes** in the [CHANGELOG](../CHANGELOG.md) for every
   release between your version and the new one. Some releases change the
   container user or migrate stored data on first start.
1. Pull the new image and recreate the containers:

   ```sh
   docker compose -f docker-compose.stack.yml pull
   docker compose -f docker-compose.stack.yml up -d
   ```

1. Open `/ops`: the header shows the running version, and every source
   should report `[ok]` after the first poll.

patchbay doesn't support running an earlier release on an upgraded database. To go
back, pin the previous image tag, and [restore](#restore) the database and the env
file that you backed up in step 1.

## Where the state lives

| Data | Where | Survives `compose down`? |
|---|---|---|
| LibreNMS database + RRD graphs | named volumes `dbdata`, `lnms_data` | yes — destroyed only by `down -v` |
| Device config history (git) | `./oxidized/repo/` | yes — and nothing can regenerate it; back it up |
| patchbay data sources, settings, model, silences, rules, webhooks + snapshots | `./data/` | yes — `patchbay.db` can't be regenerated; [back it up](#back-up-and-restore) |
| The key to patchbay's saved credentials | `./data/patchbay.key` | yes — [back it up](#back-up-the-key-file), apart from the database |
| LibreNMS API token | inside `dbdata` | destroyed by `down -v` — regenerate it, and save the new one on **Settings** or in `data/.env` |

## Tearing down

Stopping is quick: the poller (`patchbay poller`) handles `SIGTERM`, so a
stop between polls takes about a second. A stop during a poll lets that poll
finish, which keeps its data and notifications together, for up to the
poller's `stop_grace_period` (1 minute in the compose files). To abort the
poll instead, send a second `SIGTERM` while it runs:
`docker compose kill -s SIGTERM patchbay-poller`. Outside a container,
press the interrupt key again.

`docker compose -f docker-compose.stack.yml down` stops everything and keeps
all data — `up -d` resumes with history intact. Adding `-v` destroys the
LibreNMS database and graph history, **including the API token** (regenerate
it on the next install, and give patchbay the new one). `./data/` and `./oxidized/`
are plain directories that no compose command touches; delete them yourself,
remembering what the table above says about `oxidized/repo/`.

One deployment principle worth stealing: run this stack on a host *outside*
the failure domain it monitors. A map of the network matters most while the
network is broken, which is exactly when a VM on the affected fabric is
unreachable. Pair that with `patchbay snapshot` shipped somewhere off-host
and you can troubleshoot with everything down.
