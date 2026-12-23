# patchbay — configuration reference

patchbay's configuration lives in two places:

- **The env file** holds what patchbay needs to start: paths, sign-in, HTTPS,
  and the MCP token. It's a file of environment variables named by
  `PATCHBAY_ENV` (default `./.env`). After you edit it, restart both services.
- **The database** holds your [data sources](#data-sources) and the settings that
  describe your network or how patchbay behaves: aliases, cables, snapshot times,
  the poll interval, and the others in [Settings](#settings). You change them on
  the **Settings** page, and patchbay uses the change from the next poll, with no
  restart.

Until you first turn on sign-in, your data sources stay in the env file instead,
because anyone who can open patchbay could change them. After that, the database
owns them, also if you turn sign-in off again. See [Who can edit data
sources](#who-can-edit-data-sources).

Real values never live in this repo. Everything is optional unless its section
says otherwise; a feature you don't configure stays off.

## Settings

On **Settings**, the gear at the bottom of the side rail, you add, edit, and
delete each cable, name, and so on as its own entry. Device and port inputs
suggest what patchbay has discovered, and they accept any other name too, because
you often add what patchbay can't discover. The page marks such a name **not
discovered**. Each entry can have a note.

A row of tabs at the top of **Settings** opens each section: **Overview**, then **Sources**
through **File**, with a divider between the four groups. **Find a setting**, at the right end
of the row, searches every section.

If something is missing or malformed, patchbay saves nothing and says what to fix
beside the input. If someone else changed the entry after you opened the page,
patchbay shows you their version, and you choose whether to replace it.
**Recent changes** lists who changed what and when, with the old and new values;
patchbay keeps the last 1,000 changes.

You can also start from the page where you notice what's missing or wrong. These
links open **Settings** with the device, port, or network filled in. Nothing is
saved until you press **Save**, and then a link takes you back:

| Where | What you can do |
|---|---|
| A device's page | Click a port's name to add a cable or an unmanaged switch, or to set the line's real speed. Under **Cabled to**, select **Same device as…** beside a neighbor that isn't a device. To give the device another name, select **add another name** at the top. |
| **Topology** | Click an unmanaged switch to name it, a wired host to say which device it is, or the internet to add your provider. In the **VLAN** view, click a device to limit the VLANs of a trunk whose config patchbay can't read. In the **Load** view, click the internet to set the line's real speed, once its connection has a port. |
| **Routed** | Click a network to set its place in the order, or to say which device one of its hosts is. |

A page shows a link only where the setting would change something there. For example, a
port whose cable a device reports has no **Add a cable**, because the report
takes precedence. For something you added, the link opens its entry instead:
select **declared** beside a cable, for example. An offline snapshot has no such
links, and neither do the pages while patchbay can't read its settings or
[the settings file](#the-settings-file) blocks the first start.

If **Settings** says "A link filled this in", you didn't come straight from one of
these pages. For example, you had to sign in first, or someone sent you the link. Check what it filled in before you save. A link can't fill in a data source.

The table gives each setting's name on the page and in [the settings
file](#the-settings-file), with the fields of an entry. [Data sources](#data-sources) has
the variables of each source. For the other settings, patchbay still reads these
variables, once, at the first start: `PATCHBAY_LINKS`, `PATCHBAY_ALIASES`,
`PATCHBAY_UNMANAGED`, `PATCHBAY_RELATED`, `PATCHBAY_WAN_NAME`, `PATCHBAY_WAN_PORT`,
`PATCHBAY_CAPACITY`, `PATCHBAY_VLAN_FILTER`, `PATCHBAY_PANELS`, `PATCHBAY_ROUTED_ORDER`,
`PATCHBAY_POLL_INTERVAL`, `PATCHBAY_LIBRENMS_DISCARDS`, `PATCHBAY_SNAPSHOT_AT`,
`PATCHBAY_SNAPSHOT_KEEP`, `PATCHBAY_ALERT_SNAPSHOT`, `PATCHBAY_ALERT_SNAPSHOT_COOLDOWN`,
`PATCHBAY_ALERT_SNAPSHOT_KEEP`, and `PATCHBAY_CONFIG_KEEP`.

| On **Settings** | In the settings file | Fields of an entry | More |
|---|---|---|---|
| Data sources | `[[sources]]` | `source`, `address`, `app_id` (phpIPAM only), optional `site` (UniFi only), optional `verify_certificate` (`true`, `false`, or the path of a CA file) | See [Data sources](#data-sources) |
| Data sources, for a plugin | `[[plugins]]` | `source`, optional `verify_certificate` (as above), and the tables `[plugins.settings]` and `[plugins.secret_env]` | See [Plugins in the settings file](#plugins-in-the-settings-file) |
| Devices | `[[devices]]` | `name`, `address` (an IP address), `snmp` (an SNMP credential's name), optional `polling = "paused"` and `was` (the earlier names of a renamed device) | See [Devices](#devices) |
| SNMP credentials | `[[snmp_credentials]]` | `name`, `version` (`"v2c"` or `"v3"`), and for v3 `user`, `level`, `auth_protocol`, `privacy_protocol`; optional `community_env`, `auth_password_env`, `privacy_password_env` | See [Devices](#devices) |
| Config backup logins | `[[logins]]` | `name`, `user`, optional `password_env` (the variable an import reads the password from, ending in `_PASSWORD`, `_SECRET`, or `_COMMUNITY`) and `enable_env` (the variable an import reads the enable password from, under the same rule) | See [Config backup logins](#config-backup-logins) |
| The login of each device | `[[device_logins]]` | `device`, `login`, `model` (an Oxidized model, such as `ios`), optional `paused = true` | See [Config backup logins](#config-backup-logins) |
| Device roles | `[[device_roles]]` | `device`, `role` (`"switch"`, `"router"`, `"firewall"`, `"ap"`, or `"hypervisor"`) | See [Device roles](#device-roles) |
| Cables | `[[cables]]` | `from`, `to` | |
| Same device, different name | `[[aliases]]` | `name`, `device` | |
| Unmanaged switches | `[[unmanaged_switches]]` | `port`, optional `name` | |
| Management controllers | `[[components]]` | `component`, `part_of` | |
| Internet connections | `[[internet]]`, one entry for each line | `provider`, optional `port` | |
| Lines slower than their port | `[[capacities]]` | `port`, `capacity` (such as `"3G"` or `"500M"`) | |
| Trunks that carry only some VLANs | `[[vlan_filters]]` | `port`, `vlans` (a list, such as `[1, 24, "30-39"]`) | |
| Patch panels | `[[patch_panels]]` | `name`, `size`, `pattern` (a regular expression) | |
| Order on the Routed map | `[[routed_order]]` | `network` | |
| Time between polls | `poll_interval` | a number of seconds | |
| Collect discard rates from LibreNMS | `librenms_discards` | `true` or `false` | |
| Pin LibreNMS devices to their DNS addresses | `librenms_pin_ips` | `"once"` (the default), `"follow"`, or `"off"` | See [Keep monitoring through a DNS outage](deployment.md#keep-monitoring-through-a-dns-outage) |
| Check for new releases | `update_check` | `true` (the default) or `false` | See [Update check](#update-check) |
| Query ISC DHCPv4 leases | `opnsense_isc_leases` | `true` (the default) or `false` | See [OPNsense API user privileges](#opnsense-api-user-privileges) |
| Query Dnsmasq leases | `opnsense_dnsmasq_leases` | `true` (the default) or `false` | See [OPNsense API user privileges](#opnsense-api-user-privileges) |
| Back up the database every day | `backup_schedule` | `true` (the default) or `false` | See [Scheduled backups](#scheduled-backups) |
| Daily backup at | `backup_at` | `"03:00"` (the default) | |
| Scheduled backups to keep | `backup_keep` | a whole number, 7 by default; 0 keeps all | |
| Daily snapshot at | `snapshot_at` | `"03:30"` | |
| Snapshots to keep | `snapshot_keep` | `"30,12m,3y,first"` | |
| Deliver snapshot copies to the share | `snapshot_share` | `true` or `false` (the default) | `PATCHBAY_SNAPSHOT_DELIVER_DIR` still works and wins. See [Snapshots](#snapshots) |
| Take a snapshot on a critical alert | `alert_snapshot` | `true` or `false` | |
| Wait between alert snapshots | `alert_snapshot_cooldown` | a number of minutes | |
| Alert snapshots to keep | `alert_snapshot_keep` | a whole number | |
| Config versions to keep | `config_keep` | a whole number | |

In the settings file, a port is `device:interface`, such as `core1:1/0/3`.
[Operator declarations](#operator-declarations), [Snapshots](#snapshots), and
the sections after them say what each setting does.

The database is the only copy of these settings unless you export them, so
[back it up](deployment.md#back-up-and-restore). An export never has credentials
in it.

### The settings file

You don't need a settings file. Use one to set up a new install, to keep your
settings in version control, or to change many entries at once. It's a
[TOML](https://toml.io) file. Each entry can have a note, which patchbay keeps
with the entry:

```toml
poll_interval = 600
snapshot_at = "03:30"

[[sources]]
source = "librenms"
address = "https://librenms.example.net"

[[sources]]
source = "vsphere"
address = "vcenter.example.net"
verify_certificate = "/data/vmca.pem"

[[aliases]]
name = "ABC123456"
device = "core1"

[[cables]]
from = "core1:1/0/3"
to = "hyp1:vmnic6"
note = "Moved from 1/0/5 when the old card failed"

[[cables]]
from = "sw1:e1/1/24"
to = "basement-tv"

[[patch_panels]]
name = "Basement"
size = 12
pattern = '\[(\d+)\]'

[[internet]]
provider = "Example Fiber"
port = "core1:1/0/16"
```

patchbay looks for `settings.toml` beside the database. To use another path,
set `PATCHBAY_SETTINGS_FILE` in the env file. patchbay never writes to the file
unless you export to it.

The names in `source` are `librenms`, `oxidized`, `phpipam`, `unifi`, `opnsense`,
`pfsense`, and `vsphere`. The file can't hold a credential: patchbay refuses a user
name or password in an address. A file that doesn't mention `sources` leaves your
data sources alone; `sources = []` deletes them all.

**On the first start**, patchbay fills its database from this file. For a
setting the file doesn't contain, it uses the matching variable, such as
`PATCHBAY_LINKS`, from the env file or the process environment. **Settings** lists
the values it couldn't import until you dismiss them. If patchbay
can't use the file, because of a mistake in it or because the file that
`PATCHBAY_SETTINGS_FILE` names is missing, it imports nothing, and it doesn't
poll until you fix the file: a poll without your settings would remove your
cables from the maps. **Settings** and the log say what's wrong.

**After the first start**, editing the file or those variables changes nothing
by itself:

- **Settings file**, on the **File** tab of **Settings**, shows how the file differs from the settings in use.
  Select the entries to import. Deletions start unselected, because deleting a
  cable's entry takes the cable off the maps. An import here never brings a
  credential, so it can't change the address of a source that has one: make that
  change under **Data sources**.
- **Settings** and the startup log list the variables that no longer do anything.
  You can delete them from the env file.

### Import and export from the command line

`patchbay settings import` makes the settings match the whole file. That
includes removals: patchbay removes every entry and resets every setting that
the file doesn't contain. The exceptions are `sources`, `plugins`, `logins`,
`device_logins`, `devices`, and `snmp_credentials`: a file that doesn't mention
one of them leaves it as it is. To see what would change first, add `--dry-run`:

```sh
patchbay settings import --dry-run
patchbay settings import
```

Both read the file beside the database, or the one that
`PATCHBAY_SETTINGS_FILE` names. To import another file, add its path.

If you manage patchbay's settings from files, run the import after each change
to the file, for example at the end of your deploy script. The command exits
with a nonzero status and imports nothing when the file has a mistake, or when it would
save a credential while [the key file](#the-key-file) is missing.

For each source that the file lists, the import takes the credential from the variables in
[Data sources](#data-sources), from the command's environment or the env file. So a
job that rotates a password can run it:

```sh
export LIBRENMS_TOKEN="$NEW_TOKEN"
docker compose exec -T -e LIBRENMS_TOKEN patchbay patchbay settings import
```

- If the variables aren't set, the saved credential stays.
- If the file doesn't list a source, the import ignores its variables and says so.
- If the file changes a source's address or its certificate check, set the
  credential's variables too, or the command imports nothing.
- If the source's address variable, such as `LIBRENMS_URL`, is also set and names
  another server than the file does, the import doesn't use the credential.
- If old source lines are still in the env file, the import uses the credentials in
  them again, even if you've since saved a newer one on **Settings**. Delete the
  lines, unless you manage the credentials there.

A config backup login's password comes from the variable that its entry names
in `password_env`, in the same way. The name must end in `_PASSWORD`,
`_SECRET`, or `_COMMUNITY`, such as `SWITCH_BACKUP_PASSWORD`, and can't be one
of the variables that patchbay or the stack reads for itself. If that variable isn't set, the saved
password stays. A file that doesn't list `logins` leaves the logins and their
passwords as they are, and the same goes for `devices` and `device_logins`:
a device that an import gives a login, or adds at another address, waits for the
saved password until you save its form on [Devices](#devices), or until the
import reads the password from its variable. A file never sends a saved password
to another device, because it can come from elsewhere. To remove them all, write `device_logins = []`. The **Import** on **Settings** never reads a password,
and it imports changes to the logins only for a signed-in session.

#### Plugins in the settings file

A [plugin that declares its settings](collectors.md#declare-your-settings) has an entry
too. Its documentation, or an export, has the names of its settings:

```toml
[[plugins]]
source = "acme"
verify_certificate = "/data/ca.pem"
[plugins.settings]
address = "https://acme.example.net"
archived = false
[plugins.secret_env]
token = "ACME_TOKEN_SECRET"
```

`secret_env` names an environment variable for each secret, which you choose. The name must
end in `_PASSWORD`, `_SECRET`, or `_COMMUNITY`, under the same rule as `password_env`.
`patchbay settings import` reads the secrets from those variables, and so does the first
start with a settings file. If a variable isn't set, the saved secret stays. If the file changes
any setting or the certificate check, set the variables too, or the command imports nothing.
A secret in the file itself is an error.

> **Import a settings file only if you trust it.** `secret_env` can name any of your
> variables that ends in `_PASSWORD`, `_SECRET`, or `_COMMUNITY`, also one for another
> source. patchbay then sends that secret to the address in the file. Before you import
> someone else's file, check each name and address in it.

A file without `plugins` leaves them as they are, and `plugins = []` removes them all.
The import works for a plugin while sign-in is off, even if the env file still owns the other
sources. It says which settings the installed version doesn't use.

If a later patchbay has the source built in, under the same name, your plugin's entry stays
on **Settings**, marked as not in use. Add the built-in source under `[[sources]]`, or delete
the entry and add the source on **Settings**, and enter the credential again. The settings
file can't have a plugin with a built-in source's name.

The command works while sign-in is off too, after the database has taken over the
sources. Until then, it imports the rest and says that it ignores the sources in the file.
If something else keeps the sources in the env file, it also exits with a nonzero status.

`patchbay settings export` prints the settings in the same format, notes
included, and `patchbay settings export PATH` writes them to a file. An export
never contains credentials, webhook URLs, or anything from the env file. It
does describe your network, and it has the addresses of your data sources if the
database owns them. Comments in a file don't survive an
import and export, but notes do.

With docker compose, run the commands in the `patchbay` container, where
`/data` is the `data` volume or your `./data` folder. To start a settings
file, edit it, and import it, with a folder on the host:

```sh
docker compose exec patchbay patchbay settings export /data/settings.toml
sudoedit data/settings.toml
docker compose exec patchbay patchbay settings import --dry-run
docker compose exec patchbay patchbay settings import
```

With the stack file's `data` volume, you can't edit the file in place. Copy it
out, edit your copy, and put it back with the one-off container that
[Move files into and out of a
volume](deployment.md#move-files-into-and-out-of-a-volume) describes:

```sh
docker compose exec patchbay patchbay settings export /data/settings.toml
docker compose cp patchbay:/data/settings.toml ./settings.toml
nano settings.toml
docker compose run --rm --no-deps -T --entrypoint sh patchbay \
  -c 'umask 077; cat > /data/settings.toml' < settings.toml
docker compose exec patchbay patchbay settings import --dry-run
docker compose exec patchbay patchbay settings import
```

To replace an exported file with a newer export, add `--force`.

## Core

| Variable | Default | Meaning |
|---|---|---|
| `PATCHBAY_ENV` | `./.env` | Path to the env file to load (set in the process environment, not in the file itself) |
| `PATCHBAY_DB` | `patchbay.db` | SQLite database path |
| `PATCHBAY_SETTINGS_FILE` | `settings.toml` beside the DB | Path to [the settings file](#the-settings-file) |
| `PATCHBAY_KEY_FILE` | `patchbay.key` beside the DB | Path to [the key file](#the-key-file). Both services need the same file |
| `PATCHBAY_TLS_VERIFY` | `1` | The default certificate check for *outbound* connections: `1`, `0`, or a CA bundle path. Each data source can have its own |
| `PATCHBAY_OPEN_SOURCE_EDITING` | `off` | `on` lets everyone who can open patchbay edit the data sources while sign-in is off. See [Who can edit data sources](#who-can-edit-data-sources) |
| `PATCHBAY_BUILD` | — | Build identity shown in the page header, so "is this the version I think it is?" has an answer. The Dockerfile sets it from the `GIT_SHA` build argument; set it yourself only if you package patchbay some other way |

### Variables for libraries

patchbay copies the env file's other variables into its own environment, for the libraries
it uses: for example,
`HTTPS_PROXY`, `NO_PROXY`, `SSL_CERT_FILE`, and `REQUESTS_CA_BUNDLE`. A variable
that patchbay's own environment already has keeps that value.

It doesn't copy a variable that changes how programs run:

- Python: `PYTHON...`, such as `PYTHONPATH`
- the system's loader and C library: `LD_...`, `DYLD_...`, `GLIBC_TUNABLES`, `GCONV_PATH`
- OpenSSL: `OPENSSL_...`, such as `OPENSSL_CONF`, and `SSLKEYLOGFILE`
- the shell: `BASH_...`, `ENV`, `SHELLOPTS`, `BASHOPTS`, `IFS`, `PS4`, `ZDOTDIR`
- where programs and your home folder are: `PATH`, `HOME`

Both services name the ones they skip in the log when they start. If you need one,
set it in the environment that patchbay starts in: under `environment:` in
`compose.override.yaml`, with `Environment=` in a Podman drop-in, or in the shell or
service that starts an install from source.

### Poll interval

**Time between polls** on **Settings** is how long `patchbay poller` waits after a
poll before the next one starts: 300 seconds by default, and from 1 second to a
day (86400). A sleeping poller notices a change within 15 seconds. `/healthz`
reports the poller stale after three intervals.

One poll runs at a time, across processes. A `patchbay poll` that starts while
another poll runs waits for it to finish, and the **Poll** button on **Ops**
answers "a poll is already running" instead of starting a second one. A lease in
the database enforces this. A running poll renews it every minute, and within
seconds if the database was busy, so a poller that dies holding it, even killed
outright, frees it within three minutes. The **Poll** button and `patchbay poll`
run the same cycle.

If you run from a checkout without `patchbay poller`, nothing polls until you
run or schedule `patchbay poll`, such as with cron, systemd, or launchd.
`patchbay poll` also takes the daily backup and snapshot when they're due, so
both follow that schedule.

### Time zone

The UI and the HTML snapshot show clock times in the server's local time, with the
zone's abbreviation, such as `2026-12-22 14:54 EST`. The daily snapshot and the
scheduled backup run by the same clock. To set the zone, put a time zone name in the
`.env` beside the stack file, such as `TZ=America/New_York`, and run
`docker compose up -d`. The default is `UTC`. Check the spelling: with a mistyped
name, patchbay shows UTC time under a wrong label. With the Podman units, put `TZ`
in `~/.config/patchbay/.env`; see [Podman](podman.md#local-changes).

Stored times, exports, backup file names, and MCP answers stay in UTC.

### Scheduled backups

The poller backs up the database once a day, with the method of `patchbay backup`
(SQLite's backup API, mode 600), into `backups/` in the data directory
(`/data/backups` in the container). The file is named `scheduled-<UTC time>.db`,
such as `scheduled-20261212T030000Z.db`. This is on unless you turn it off.

Three settings, under **Backups** on **Settings**:

- **Back up the database every day** (`backup_schedule`) is on by default.
- **Daily backup at** (`backup_at`) is a 24-hour time, `03:00` by default, in the
  poller's local time, which is the container's `TZ`: patchbay has no time zone
  setting of its own. The first poll at or after that time takes the backup. A
  backup that fails is tried again an hour later, until one works. patchbay skips a
  backup that would leave less than 64 MiB free on the disk, and shows that as a
  failed one. Before it skips one, it deletes the scheduled backups past the number
  to keep.
- **Scheduled backups to keep** (`backup_keep`) is 7 by default. After a backup
  succeeds, patchbay deletes the oldest `scheduled-*` backups past this number. 0
  keeps all of them. Each backup is as large as the database.

The pruning removes only files with the `scheduled-<time>.db` name. It never removes
a backup that an upgrade took (`pre-upgrade-*`), one that **Back up now** made
(`on-demand-*`), or a file that you wrote with
`patchbay backup`. A backup never goes to `PATCHBAY_SNAPSHOT_DELIVER_DIR`, because
that directory is meant for a sync client: if the delivery directory holds the
backup folder, the backup fails and says so.

**Settings** shows when the last backup ran, its size, and whether it failed. A
failed backup also shows on **Ops**, and never fails a poll. With sign-in on,
**Settings** links to **Download a backup**, which lists the scheduled backups, the
ones that **Back up now** made, the ones an upgrade took, and the files that `patchbay backup` named itself
(`patchbay-*.db`), and says what the file holds, that you need the key file to restore
the credentials, and when TLS is off. With sign-in off, patchbay offers no download:
copy the files from `data/backups/`. See
[Back up and restore](deployment.md#back-up-and-restore).

#### Back up now

**Back up now** on **Ops**, and on the last screen of setup, makes a backup at once,
`on-demand-<UTC time>.db` in the same folder. It takes a signed-in session, and it
works with scheduled backups off. It doesn't count as the day's scheduled backup.

patchbay keeps the newest five of these, and removes older ones when it makes
another. It never removes a scheduled backup for one. There is no setting for this.

The page says so when it makes no backup: another one is running, the disk is
full or would have less than 64 MiB left, patchbay can't write to the folder, or the
folder is inside `PATCHBAY_SNAPSHOT_DELIVER_DIR`.

### Update check

Once a day, the poller asks GitHub for the latest patchbay release. **Ops** then
shows the version that runs, says when a newer release exists, and shows the
steps that upgrade it, one collapsed block for each way to install (Compose with
pinned image tags, Compose with `latest`, and the Podman bundle), with the Podman
block open when patchbay runs under Podman, else the Compose-pinned block. The Compose-pinned block names the new version for
`PATCHBAY_VERSION` and `PATCHBAY_ENGINES`. It also says
when the last check ran, in minutes, hours, or days like the rest of the UI, and
when that check failed. A failed check raises no alert and fails no poll. The
**Check now** button beside that line asks right away and updates the line. It
sends the same request, at most once a minute: a second click within the minute
shows the stored answer. While the check is off, the button is gone, and the
line says so.

The check is on by default. **Check for new releases** on the **Polling** tab of
**Settings** (`update_check` in `settings.toml`), turns it off. When it is off,
patchbay sends no request, and **Ops** shows the version alone. The poller reads
the setting again just before each request, so turning it off stops the next one
at once. Turning it on again lets the next poll check, however long ago the last
check ran. There is no environment variable.

The check sends one request, and nothing else:

- `GET https://api.github.com/repos/dsmorgan/patchbay/releases/latest`, with no
  query string, no body, no cookie, and no credential.
- The headers `User-Agent: patchbay` (without a version), and
  `Accept: application/vnd.github+json`, and the headers of the HTTP library
  (`Accept-Encoding`, `Connection`). Nothing in the request names your install,
  its version, its address, or its sources. GitHub still sees the address that
  the request comes from, as any web server does.
- A proxy that the environment of the process that asks names (`HTTPS_PROXY`) carries the request: the poller's, daily, or the web service's, on **Check now**.

patchbay reads the release's tag from the answer, ignores a draft or a
pre-release, and compares the tag with the running version as numbers, so 0.40.0
is newer than 0.4.0. It keeps the tag, when the check ran, and the reason a
check failed, in its database. Only the poller makes the request on its own:
the web service and its **Poll** button never do, and `patchbay demo` and the
test suite never do either. The web service asks only when you click **Check
now**. The poller asks at most once a day, whether the last check succeeded or
not.

## Serving the UI

For the steps, see [Use HTTPS or a reverse proxy](deployment.md#use-https-or-a-reverse-proxy).

### TLS

| Variable | Default | Meaning |
|---|---|---|
| `PATCHBAY_TLS` | `off` | `off` = plain HTTP (fine on a trusted LAN or behind a TLS-terminating reverse proxy); `direct` = patchbay serves HTTPS itself |
| `PATCHBAY_TLS_CERT` | — | PEM certificate chain path (required for `direct`) |
| `PATCHBAY_TLS_KEY` | — | PEM private key path (required for `direct`) |

In `direct` mode patchbay watches both files and cycles its listener when they
change, so any ACME automation that drops renewed files — a
[Certwarden](https://www.certwarden.com/) pull script, a certbot deploy hook,
`acme.sh` — works with no patchbay-specific integration and no manual restart.
Reverse-proxy termination (nginx, Caddy, a NAS's built-in proxy) is equally
supported: leave `PATCHBAY_TLS=off` and bind patchbay to localhost or a
container network.

### Allowed hosts

| Variable | Default | Meaning |
|---|---|---|
| `PATCHBAY_ALLOWED_HOSTS` | any | Comma-separated hostnames or addresses patchbay answers to, each with an optional `:port` (without one, any port matches; `:80` and `:443` also match a request that names no port). A request naming any other host gets `400`. `localhost`, `127.0.0.1`, and `::1` are always allowed. An entry written as a URL is read as its host and port, with a warning on `/ops` and at startup. If the variable is set but no entry is usable, only the loopback names are allowed |

Set this whenever sign-in is off (`PATCHBAY_AUTH=none`, or no password has
been set). A new install from the stack file signs in from its first setup and
doesn't need it. Without it, a web page you visit can
point its own hostname at patchbay's address (DNS rebinding) and use the UI
from your browser as if it were you; `/ops` shows a warning in that case.
List every name you reach patchbay by, for example
`PATCHBAY_ALLOWED_HOSTS=patchbay.example.net,192.0.2.10:8113`.

An entry's port must be the one your browser or client connects to, not
the one patchbay listens on. The example compose files publish the
container's port 8080 on host port 8113, so list `:8113`. When you run
`patchbay web` from a checkout, it listens on port 8080 by default, so list
`:8080`. To match any port, leave the port off.

patchbay checks the `Host` header and every `X-Forwarded-Host` value. Behind
a reverse proxy, list the public name. If the proxy rewrites `Host` to the
upstream's name and sends the public one in `X-Forwarded-Host`, list both,
unless the upstream's name is `localhost` or a loopback address.

This setting lives in the env file only; `/ops` shows its value under
*serving*.

### Behind a reverse proxy

The proxy must pass on the host name that the browser asked for, with its port
if the address has one: in the `Host` header, or in `X-Forwarded-Host`.
patchbay compares it with the address of the page that sent a form, and
refuses a form from any other site. If the proxy passes on neither, pages
open, but sign-in and every other form get `403` with
`cross-origin request rejected`.

- **Caddy and Traefik** pass `Host` on by default.
- **nginx** doesn't: its default is `proxy_set_header Host $proxy_host`, the
  upstream's name. Set both of these where you have `proxy_pass`. `$http_host`
  keeps the port, and `$host` drops it:

  ```nginx
  proxy_set_header Host $http_host;
  proxy_set_header X-Forwarded-Proto $scheme;
  ```

When `X-Forwarded-Host` holds several names, patchbay takes the first one,
which is the browser's.

### Authentication

patchbay never changes a network device, and authentication is a gate, not an
identity system:
no user accounts, no roles. What it protects is visibility — configs, drift,
and topology describe your real network — plus the `/ops` action triggers and the **Settings** page. While sign-in is off,
the [data sources](#who-can-edit-data-sources) are read-only there.

| Variable | Default | Meaning |
|---|---|---|
| `PATCHBAY_AUTH` | `none` | `none`, `password`, or `oidc`. Unset, a password in the env file or the database, or a pending setup, means `password` |
| `PATCHBAY_PASSWORD_HASH` | — | The password, as the output of `patchbay hash-password`. It turns sign-in on unless `PATCHBAY_AUTH` says otherwise |
| `PATCHBAY_PASSWORD` | — | The password in plain text (works, but prefer the hash). It turns sign-in on unless `PATCHBAY_AUTH` says otherwise |
| `PATCHBAY_SESSION_HOURS` | — | How long a sign-in lasts, in hours, from `1` to `8760` (365 days). When set, it wins over **Settings** and locks its control; unset, the lifetime is the one chosen on **Settings**, 30 days by default. See [Sign-in lifetime](#sign-in-lifetime) |
| `PATCHBAY_SESSION_SECRET` | auto | Cookie-signing secret. Auto-generated once and persisted in the DB when unset; set explicitly only to share sessions across replicas |

Each session is bound to the auth settings it was issued under. Changing
`PATCHBAY_AUTH`, the password (`PATCHBAY_PASSWORD_HASH` or
`PATCHBAY_PASSWORD`), or the OIDC endpoints, client ID, or identity path signs
everyone out. A failed password sign-in answers after a short delay, and
attempts are paced across all clients; while the queue is long, sign-in asks
you to try again in a minute.

#### Sign-in lifetime

A sign-in lasts 30 days unless you choose otherwise. Choose the lifetime on
**Settings > Sign-in and MCP token**, under **Sign-in lifetime**: 12 hours,
1 day, 7 days, 30 days, 90 days, or 1 year. `PATCHBAY_SESSION_HOURS` in the
environment or the env file wins over the choice, and Settings then shows the
value and turns its control off. A value below 1 hour or above 8760 hours
(365 days) is held to that bound, with a warning in the log and on **Ops**; a
value that isn't a number means 30 days, with the same warning.

- **A shorter lifetime applies at once.** Each sign-in carries the time it
  was issued, and patchbay checks it against the lifetime in force on every
  request, so the sign-ins older than a new, shorter lifetime end at their
  next request, your own too if it is older. A shorter lifetime chosen on
  **Settings** also stores a cutoff, so those sign-ins stay ended if you
  choose a longer lifetime later; a shorter `PATCHBAY_SESSION_HOURS` stores
  none, so use **Sign out everywhere** when the point is to end sign-ins for
  good. A longer lifetime doesn't lengthen a sign-in already issued; it
  applies from the next sign-in. Nothing on **Settings** renews a sign-in,
  so a copied cookie can't extend itself. The same holds for OIDC sign-ins.
- **Sign out everywhere**, on the same page, ends every sign-in, in every
  browser and on every device, your own too: patchbay clears its cookie and
  shows the sign-in page. It works whether the env file or the database owns
  the password, and in OIDC mode.
- **HTTPS.** Without HTTPS, the sign-in cookie travels in plain text, and
  anyone who copies it on the network is signed in until it expires. When the
  lifetime is longer than 30 days and the Settings page reached patchbay
  without HTTPS, Settings says so. Serve patchbay over HTTPS
  (`PATCHBAY_TLS=direct` or a reverse proxy that sets `X-Forwarded-Proto`),
  or choose 30 days or less.
- Changing the lifetime or signing out everywhere needs a signed-in session,
  and history records both.

A sign-in issued before 0.44.0 lasts until its own expiry, 12 hours or the
`PATCHBAY_SESSION_HOURS` of that time, whatever the lifetime is now. **Sign
out everywhere** ends it at once.

#### First-run setup and the stored password

A new install from the stack file starts in *setup mode*: the stack file sets
`PATCHBAY_STACK` to its revision, and a start that finds no database and that
variable has no password yet. Until someone sets one, patchbay serves the
setup page (`/setup`) and `/healthz`, and nothing else: every other page
redirects to `/setup`, and `/mcp` answers `404`. `/healthz` answers `200`
while setup is pending, because a container that waits for its owner has
nothing wrong with it. An install that already has a database, a checkout, the
demo, and a compose install without `PATCHBAY_STACK` never start in setup
mode, and keep the sign-in mode they have, including `none`. Nor does a new
install whose env file sets a password (`PATCHBAY_PASSWORD_HASH` or
`PATCHBAY_PASSWORD`): sign-in is on with that password from the first start.
Its database still waits for a password of its own, so if that variable
later leaves the env file, the install starts in setup mode, not open.

A running service never creates the database: only its start does, or a command
that you run, such as `patchbay show`. If the file goes missing while patchbay
runs, every page behind sign-in answers `503` and says so, and polls fail, until
you put it back or restart the web service and the poller. A restart with no
database makes a new one, which in the stack begins setup.

Each start in setup mode makes a setup code, such as `4F7K-92QM`, and prints
it in the log with the address:

```text
patchbay 1.0.0, stack revision 2
This install has no password yet.
Open http://<this host>:8113/setup and enter the setup code 4F7K-92QM
(That is the stack file's port. If you changed it, with PATCHBAY_PORT in Compose or PublishPort= in the Podman unit, use yours.)
```

In the stack, the address shows the port that the stack file publishes, 8113,
and so does the web server's last start line. The app listens on 8080 inside
its container, which no browser can open. Under Podman, the log names the
Podman commands instead of the Compose ones.
When you run `patchbay web` from a checkout, it shows the port that it listens
on. The address uses the scheme that patchbay serves. The code uses letters and
digits that don't look alike, appears nowhere else, and is stored only as a
hash. It works once: a restart makes a new code and ends the old one. The
setup page has the same brake as sign-in on wrong attempts, and the password
must have at least 8 characters. When the code and the password are right, the
password's hash goes in the database, sign-in is on (`password` mode), and
that browser is signed in.

The setup page also offers **Restore from a backup**, for an install that
moves to a new host: it takes the setup code, a backup of the database, and
the key file, instead of a password. The install then has the backup's
password. [Restore on a new host from the setup
page](deployment.md#restore-on-a-new-host-from-the-setup-page) has the details.

`patchbay access set-password` does the same from the host, and is the fix for
a forgotten password:

```sh
docker compose exec patchbay patchbay access set-password
printf '%s\n' "$NEW_PASSWORD" | docker compose exec -T patchbay patchbay access set-password --stdin
```

It asks twice, without echo, or reads the first line of standard input with
`--stdin`. It replaces any stored password, turns sign-in on for an install
that had it off, and ends every session, because each session is bound to the
password. It needs access to the container, which is access to the database
anyway. It refuses, and says so, while the env file sets the password.

A signed-in session changes the password on the **Sign-in** tab of **Settings**,
by entering the current one. No page turns sign-in off: set
`PATCHBAY_AUTH=none` in the env file for that.

The env file wins. While the environment or the env file sets
`PATCHBAY_AUTH`, `PATCHBAY_PASSWORD_HASH`, or `PATCHBAY_PASSWORD`, the
database's password is unused, **Settings** says that the env file owns sign-in
and has no controls, `patchbay access set-password` refuses, and
`patchbay hash-password` and the variables work as before. A password in the
environment or the env file turns sign-in on: a `PATCHBAY_PASSWORD_HASH` or
`PATCHBAY_PASSWORD` without `PATCHBAY_AUTH` means `password` mode with that
password, whether or not the database has one, and replaces a stored password.
Only `PATCHBAY_AUTH=none` turns sign-in off, password or not. OIDC stays in the
env file.

Whether the database holds a password decides whether sign-in is on, so
patchbay never guesses it. The web service reads it at the start, waiting up
to 30 seconds for a busy database, and doesn't start without it. After that, a
busy database answers with what patchbay last read. A new install needs no env file and no `PATCHBAY_ALLOWED_HOSTS`:
sign-in is on from setup.

| Variable | Default | Meaning |
|---|---|---|
| `PATCHBAY_STACK` | — | The stack file's revision. Set by the stack file, not by you: it tells a new database that the stack file started it, so the first start waits for a setup code |

`oidc` runs a standard authorization-code flow against any OAuth2/OIDC
provider, described generically — endpoints plus a claim path, no
vendor-specific code:

| Variable | Default | Meaning |
|---|---|---|
| `PATCHBAY_OIDC_CLIENT_ID` | — | Required |
| `PATCHBAY_OIDC_CLIENT_SECRET` | — | Required |
| `PATCHBAY_OIDC_AUTH_URL` | — | Required: the provider's authorization endpoint |
| `PATCHBAY_OIDC_TOKEN_URL` | — | Required: the token endpoint |
| `PATCHBAY_OIDC_USERINFO_URL` | — | Preferred identity source when set; otherwise the id_token's claims are used |
| `PATCHBAY_OIDC_SCOPES` | `openid email profile` | Requested scopes |
| `PATCHBAY_OIDC_IDENTITY_PATH` | `email` | Dot-path to the identity claim, such as `email`, `preferred_username`, or `sub` |
| `PATCHBAY_OIDC_ALLOWED` | any | Comma-separated identities allowed in; unset = any authenticated identity, so every account at the provider can sign in; `patchbay web` then logs a warning at startup, and **Ops** shows one. Checked on every request, so removing an identity ends its session |
| `PATCHBAY_OIDC_REDIRECT_URL` | derived | Exact redirect URL registered at the provider; derived from the request (honoring `X-Forwarded-Proto`) when unset |

With the default identity path, `email`, patchbay accepts the email only
when the provider marks it verified (`email_verified` is `true`). A provider
that omits `email_verified` can't sign anyone in by email: an unverified
address is whatever the account holder typed. Microsoft Entra ID and GitHub
omit it. For Entra ID, set `PATCHBAY_OIDC_IDENTITY_PATH` to a claim the
provider controls, such as `preferred_username` or `sub`. For GitHub's user
endpoint, use `login` (its `id` is a number, which patchbay doesn't accept
as an identity). List those values in `PATCHBAY_OIDC_ALLOWED`.

The token-endpoint exchange trusts the id_token over TLS (standard for the
direct back-channel) and uses `PATCHBAY_TLS_VERIFY` for that connection —
so **don't set `PATCHBAY_TLS_VERIFY=0` while using OIDC**: a disabled verify
lets a MITM on the token endpoint forge identities. Keep it `1` (or a CA
bundle path) in any OIDC deployment. With OIDC on and `PATCHBAY_TLS_VERIFY=0`,
`patchbay web` logs a warning at startup and **Ops** shows one at the top.

### MCP endpoint

patchbay can answer an AI assistant's questions over the
[Model Context Protocol](https://modelcontextprotocol.io) (MCP): where a
MAC address or host is, what state a device and its ports are in, how the
network is cabled and routed, where IPAM and the network disagree, which
alerts are open and since when, which device configs changed, and how
fresh the data is. The tools are read-only: they open the database
read-only and can't change settings, silences, or devices.
[ADR-0004](adr/0004-mcp-server.md) records the design.

| Variable | Default | Meaning |
|---|---|---|
| `PATCHBAY_MCP_TOKEN` | — | Bearer token for `/mcp`, set in the env file. It wins over a token created on **Settings**. With no token anywhere, `/mcp` answers `404`. Treat it like a password: patchbay never shows, logs, or returns it, and `/ops` says only whether it's set |
| `PATCHBAY_MCP_CONFIG_DIFFS` | off | Register the `config_diff` tool, the only tool that returns config text (`on`/`off`; also `true`/`false`, `yes`/`no`, `1`/`0`). Off, the tool is absent from the tool list and no config text leaves patchbay. An unreadable value warns and stays off. Restart the web UI, or `patchbay mcp`, after you change it. `/ops` shows whether it's on |

To turn the endpoint on, create a token on **Settings**, under **MCP token**,
with **Create a token**. patchbay shows the token once, on the page that
answers, and keeps only a SHA-256 hash of it and the time you created it;
copy the token before you leave that page. The token works at once, with no
restart. **Revoke the token** turns `/mcp` off again, and **Create a new
token** replaces the current one, which stops working. **Recent changes** on
**Settings** records each create and each revoke, with the time and who did
it, and never the token or its hash. The token appears in no page, export,
snapshot, log, or MCP answer.

Creating and revoking take a signed-in session; with OIDC, every identity that may sign in can do it, because patchbay has one role. With `PATCHBAY_AUTH=none`,
**Settings** has no controls and says why. Set the token in the env file
instead: generate a long random token, set it, and restart the web UI.

```sh
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
```

```sh
PATCHBAY_MCP_TOKEN=<token>
```

The env file wins. While `PATCHBAY_MCP_TOKEN` is set, only that token opens
`/mcp`, **Settings** says that the env file sets the token, and the controls
are off. A token you created on **Settings** stays in the database, unused,
and opens `/mcp` again if you remove the variable.

The endpoint is Streamable HTTP at `/mcp` on the web UI's port. Each request
needs the header `Authorization: Bearer <token>`; a missing or wrong token
gets `401`. The token replaces the session cookie on `/mcp` in every
`PATCHBAY_AUTH` mode, and opens nothing else: the cookie never opens `/mcp`,
and the token never opens a page. `PATCHBAY_ALLOWED_HOSTS` and the
cross-origin check still apply, so list the name your assistant uses.

The examples below use port 8113, the host port the example compose files
publish. If you run `patchbay web` from a checkout, use its port instead:
8080 by default.

To add patchbay to Claude Code:

```sh
claude mcp add --transport http patchbay http://patchbay.example.net:8113/mcp \
  --header "Authorization: Bearer <token>"
```

For a client that reads a JSON configuration file, the entry looks like
this:

```json
{
  "mcpServers": {
    "patchbay": {
      "type": "http",
      "url": "http://patchbay.example.net:8113/mcp",
      "headers": {"Authorization": "Bearer <token>"}
    }
  }
}
```

patchbay doesn't require TLS for `/mcp`. On a LAN-only install the token
crosses the same network as the UI's session cookie; for TLS, use
`PATCHBAY_TLS=direct` or a reverse proxy.

`patchbay mcp` serves the same tools over stdio, for a client on the
container host or a local demo database. It needs no token: whoever can
launch it can already read the database file.

```sh
claude mcp add patchbay -e PATCHBAY_DB=/path/to/demo.db -- patchbay mcp
```

| Tool | Answers |
|---|---|
| `freshness` | When the last poll finished, and when each configured source last collected successfully. A source that keeps failing, or has never succeeded, is listed as stale |
| `find(query)` | Where a MAC address (any common format), IP address, hostname, or alias is: the device, the port the normalizer placed it on (once per address, for a MAC that holds several), every switch port that learned the MAC, the cables at it, its IPAM record, and whether the topology and routed maps draw it. A host is found by the hostname patchbay shows, its DHCP hostname, or IPAM's name for its address. A DHCP hostname or IPAM name that belongs to another device doesn't count. If patchbay shows a host under a device's name and nothing else links the two, a note says so. An address or name that only IPAM records leads to the MAC address in its IPAM record, if a source sees that MAC address. A note says when only IPAM makes the link. An endpoint that may be placed where the MAC no longer is carries `stale`, and a MAC-table entry on a down or mirror port, or from a switch that is down or that no source has refreshed for 2 hours, carries `residue`, because neither says where the MAC is now. For the name of an internet provider or a VPN tunnel, as `links` returns it, the answer is a note that says what it is, and the maps that draw it |
| `alerts(history, since_hours, limit)` | Open alerts with severity, first seen, and whether the engine holds them; silenced alerts apart; with `history`, the engine's events from the last `since_hours` (default 24, up to 2,160), newest first and at most `limit` (default 50, up to 200). `history_truncated` says when the window holds more |
| `device(name, show_all, port)` | One device as its page shows it: status and last-seen time, then each port's oper and admin status, speed, rates, VLANs with when the config they come from was backed up, the cables at it, and the endpoints on it; also its links, including a firewall VM's edge to its hypervisor, VPN tunnels, guest VMs, and wireless clients. A device that is down, or that no source has refreshed for 2 hours, gives no current rates or temperature. `mgmt_ip` is always an IP address; a firewall you configure by hostname gives that name as `mgmt_host`. `name` can be an alias, and case, surrounding spaces, and a DNS domain don't matter, as in `find`. Like the page, it lists idle logical ports only with `show_all`. Each port lists 10 endpoints unless you name it with `port` |
| `spare_ports(device, port)` | Free ports that could take the cable from a port and carry the same VLANs, best first, as the **Device** page's **Spares** toggle lists them: the target port's VLANs and speed, and for each spare how it matches (`exact`; `superset`, with the tagged VLANs it adds; or `trunk`, for an access port's VLAN untagged on a trunk), its speed and whether that is fast enough, and whether its VLANs come from an old backup, whether it may be in use (a description, or up in the last 7 days), whether it is on the same module as a dead cabled port, and whether patchbay could tell that the cable's VLANs reach its switch. A spare on another switch is left out and counted in `excluded` when no path of up cables between switches carries each of the cable's VLANs to it from the cabled port's switch (or, if that switch is dead or cut off, from the switches its cables carried each VLAN to), when a VLAN goes no further than the spare's switch, when its switch's cables to other switches are all down, or when its switch's port list is stale; `target_notes` has caveats about the cabled port, such as an old backup. VLAN filters you set apply. For a hypervisor NIC, or another port that isn't a switch's, it matches the switch port at the far end of the cable. `device` can be an alias, as in `device`. At most 25 spares; `candidate_count` counts them all. `reason` says why there's no list, for example when the port's VLANs aren't known |
| `links(slow_only, hosts)` | The topology map's edges: both ends with their status and how long ago each was seen, who reported each edge, speed, utilization now and over 24 hours, and VLANs. Utilization now comes only from an end on a device that is up and not stale. A wired host reads `up` only while a source still sees it on a port that isn't down, on a switch that is up and not stale, and `unknown` otherwise. `slow_only` keeps the edges the map draws as slow, at or below 100M, wired hosts included. The slow-link alert checks cables only, so a wired host that only a switch MAC table shows can be slow here without an alert. `hosts` adds wired hosts to the full list, with any edge that touches one, which the map also hides by default |
| `drift` | Where IPAM and the network disagree: live addresses IPAM lacks, documented fixed addresses that no source observes and no up device holds, and hostname or MAC conflicts, judged against each address's current holder: a DHCP lease outranks an ARP entry, which outranks a wireless controller's client address, and an older sighting is a previous holder's. A hostname conflict's `live` value is the holder's DHCP hostname, from its lease, its static mapping, or the controller's DHCP hostname field, never the controller's alias; an address whose holder has no DHCP hostname has no hostname conflict. An address held by another MAC of the host IPAM names is no MAC conflict: it's in `same_host`, with IPAM's MAC, the live MAC, and the switch ports that learn the live MAC, and counts as in sync. A bond in balance-alb mode (Adaptive Load Balancing) answers ARP this way. Only evidence that the device holding the address can't forge counts, since LLDP and DHCP names are whatever a device says it is: the switches must learn the live MAC only on ports cabled to the host, where a cable is one you declared, or one LLDP or another source found to a device a collector polls under the host's name whose own NICs include both IPAM's MAC and the live MAC: a polled device's name can be its own claim, its interface table ties the two MACs together. A port cabled to a switch with its own MAC table is transit. Each of those ports must learn no MAC but the host's own, and a switch must still have IPAM's MAC in its table, which LibreNMS can keep for days. The live MAC stays a conflict when it's another device's NIC (a VM's vNIC included), a Wi-Fi client, or reports a DHCP hostname that names another host, and when a port that learns it has no cable, or a cable to anything else. A declared cable counts until you change it, so update it when you re-patch the port. Its `external` list leaves out the firewall's own interface addresses and, with OPNsense, addresses on the WAN network, which IPAM doesn't document by design. While LibreNMS devices are pinned to their DNS addresses, `unpinned` lists the LibreNMS pins to fix, one entry for each problem (`differs from DNS`, `no DNS answer`, `write failed`, or `DNS and IPAM disagree`) with the device's DNS and IPAM addresses, override, and who set it; `pin_refusal` is one entry while LibreNMS refuses patchbay's writes, with the HTTP status, when it refused, when a poll next tries, the devices waiting, and how to fix it; `pin_mode` is `once`, `follow`, or `off`, and `pinning` is false while it's `off` |
| `routed` | The routed view: each network with its subnets, routers, gateways, and hosts; default routes and their gateways, with the status `not monitored` for one the firewall doesn't monitor, and `forced down` for one that someone marked as down there; VPN tunnels; multi-homed hosts; and the hypervisor and AP boxes |
| `config_changes(device, since_hours)` | Which configs changed, when, and by how many lines, from the history `/configs` shows: the firewall revisions patchbay stores and the Oxidized history. Metadata only, never config text. Covers the last `since_hours` (default 168, up to 8,760), at most 50 changes, newest first; `device` narrows it to one device. Each change names the revision `config_diff` takes. The answer says whether `config_diff` is on, and when it's off, names `PATCHBAY_MCP_CONFIG_DIFFS` |
| `config_diff(device, revision)` | Only with `PATCHBAY_MCP_CONFIG_DIFFS=on`. One change as a scrubbed unified diff against the revision before it. The page `/configs/<device>?v=<revision>` opens the same revision. See [Config diffs](#config-diffs) |

Long lists stop at a limit and the answer sets `truncated`. Counts, such
as a port's `endpoint_count`, stay exact.

Hostnames and descriptions come from the network itself, such as DHCP and
LLDP, so a hostile device can name itself with text aimed at the assistant.
IPAM notes, alert text, config commit messages, and config diff lines are
free text too. The tools can't change anything, and no one text value in an
answer runs past 1,000 characters, but tell your assistant to treat those
fields as data.

The `alerts` tool leaves out the error a failed snapshot or alert transport
recorded, because an error can name a setting's value, such as
`PATCHBAY_SNAPSHOT_DELIVER_DIR`. The **Alerts** page still shows it.

#### Config diffs

Config text leaves patchbay only through `config_diff`, and only after you
turn it on with `PATCHBAY_MCP_CONFIG_DIFFS=on`. Each diff passes through
the snapshot's scrubber, which redacts passwords, keys, pre-shared keys,
SNMP communities, API keys and tokens, password hashes and encrypted
values, private key blocks and long base64 key material, URL credentials,
and tokens in URL paths and queries, in patchbay's firewall revisions and
in Oxidized text alike. The scrubber errs toward redacting too much: a
`cipher` keyword's algorithm, a 128-character hex digest, an SSH public
key, the rest of a line after an XML attribute named `key` or a word such
as `token`, and a URL's path when a segment is 16 characters or longer
read as redacted too. It can't recognize a secret that no keyword or
shape announces, such as a PPP `chap-secrets` line, a `user:password@host`
without a URL scheme, or a token under 16 characters in a URL path. patchbay scrubs both
revisions whole before it diffs them, so a key block split across a hunk
never shows. A secret whose value alone changed leaves no diff line, and a
new one shows redacted.

A diff never carries a whole file:

- It shows three lines of context around each change.
- It stops at 200 lines, and cuts any line at 200 characters; `truncated`
  says when it did. `lines_added`, `lines_removed`, and `diff_line_count`
  always describe the whole diff.
- A device's first capture has nothing to diff against, so `withheld` reads
  `baseline` and the answer has no diff lines.
- A revision under 20 lines is too short to show any of: one change and
  its context would be a third of it or more. `withheld` reads `small`,
  and the answer gives only the line counts. A one-line config is one such
  file.
- When the lines a diff would show reproduce half or more of either
  revision (context counts toward both), `withheld` reads `rewrite`, and
  the answer gives only the line counts. Many small changes spread through
  a file count here, not only a change that replaces most of it.

`config_changes` counts lines on the same scrubbed text, so a change with 0
lines added and 0 removed touched only redacted values. To count Oxidized
changes, it reads their text from Oxidized but returns none of it.

Both config tools give Oxidized less time than the `/configs` pages do. A
tool starts no new Oxidized request once 8 seconds have passed since its
first one, and each request gives up after 3 seconds without a connection
or 5 seconds without a complete answer. `config_changes` lists the nodes whose history
it didn't read in `unread`, and a change it didn't count keeps null
counts. `config_diff` answers that Oxidized was too slow.

### Config history

patchbay stores the config of an OPNsense firewall, and of each device whose config a
[plugin](collectors.md#config-history) reports. It keeps the newest 50 revisions of
each one, and deletes older ones when a poll stores a new revision. To keep another
number, change **Config versions to keep** on **Settings**; `0` keeps everything.

The **Configs** pages, snapshots, and `config_diff` show config text
through the same scrubber, for the revisions patchbay stores and
for Oxidized text alike, so a secret that Oxidized's own filters or the
collector's capture miss shows redacted everywhere. When the scrubber
redacts anything, the page says how many lines or elements it redacted.
A diff compares the scrubbed texts: a secret the scrubber redacts whose
value alone changed leaves no diff line, and the page reads "No
differences outside redacted values."

Firewall revisions that patchbay stores are also redacted when the
collector captures them: each secret-bearing XML element holds a short
stamp of its value, keyed per install, in place of the value. The
**Configs** pages show those stamps, so a rotated key reads as a changed
line. Snapshots and `config_diff` show `redacted` in their place, since
that text leaves the host. When an upgrade extends the capture rules,
patchbay re-redacts the stored revisions once, the first time it opens
the database.

### Snapshots

| Variable | Default | Meaning |
|---|---|---|
| `PATCHBAY_SNAPSHOT_DIR` | `snapshots/` beside the DB | Where `patchbay snapshot` and the `/snapshots` page write the self-contained HTML files: each timestamped one in a folder for its year, and a stable `patchbay-latest.html` at the top. See [Snapshot layout](deployment.md#snapshot-layout) |
| `PATCHBAY_SNAPSHOT_DELIVER_DIR` | — | The folder each finished snapshot is copied to (a mounted off-site share), for an install that sets it. It wins over **Deliver snapshot copies to the share** below. Kept separate from the local directory so a delivery failure never costs you the snapshot; copies land under a temporary name and are renamed, so a sync client never picks up a half-written file |

Change the rest on **Settings**:

| On **Settings** | Default | Meaning |
|---|---|---|
| Daily snapshot at | — | Local time at which the poller writes one snapshot a day. Empty: only when you take one |
| Snapshots to keep | 30 days, 12 months, 3 years, and the first one ever | See [Snapshot retention](#snapshot-retention) |
| Take a snapshot on a critical alert | off | Writes a snapshot when a critical alert is raised, or an alert becomes critical |
| Deliver snapshot copies to the share | off | Copies each snapshot to `/share`, which the stack file mounts, with the layout and modes of `PATCHBAY_SNAPSHOT_DELIVER_DIR`. Set `PATCHBAY_SHARE` in the stack file's `.env` to a folder that your sync client reads. **Settings** says "There is no share" when `/share` isn't mounted, and says that the env file sets the folder while `PATCHBAY_SNAPSHOT_DELIVER_DIR` is set. Backups never go to the share |
| Wait between alert snapshots | 60 minutes | At most one alert snapshot in this time, whatever raised it. `0` means no wait |
| Alert snapshots to keep | 10 | The newest ones in each directory. `0` keeps all of them |

A snapshot is one fully self-contained HTML file — interactive topology map,
every device and port (802.1Q included), links, VLANs, subnets, endpoints, gateways, 24h
traffic graphs for linked ports, and the latest device configs with secrets
redacted. It needs no network to open. Point your off-host sync at the
snapshot directory, or at the share (or `PATCHBAY_SNAPSHOT_DELIVER_DIR`) when the sync
client runs as another user: patchbay writes the local snapshots readable by
its own user alone (mode 600) and the delivered copies readable by everyone
(644). `patchbay-latest.html` is the stable name to serve or ship. Configs
are scrubbed, but the file still describes a real network — treat it as
sensitive.

#### Snapshot retention

**Snapshots to keep** on **Settings** has a number for days, weeks, months, and
years, and a checkbox for the first one ever. Each is a *tier*, and a timestamped
snapshot survives pruning if any tier claims it. In the settings file,
`snapshot_keep` lists the tiers as terms with commas between them:

| Term | Tier | Keeps |
|---|---|---|
| `<n>` or `<n>d` | daily | The earliest snapshot of each of the last `n` calendar days |
| `<n>w` | weekly | The earliest snapshot of each of the last `n` weeks (Monday to Sunday) |
| `<n>m` | monthly | The earliest snapshot of each of the last `n` calendar months |
| `<n>y` | yearly | The earliest snapshot of each of the last `n` calendar years |
| `first` | first | The oldest snapshot ever taken |

- `0` in a tier means unlimited for that tier: `0m` keeps the first of
  every month. In the settings file, a bare `0` keeps every snapshot; on the page,
  select **Keep every snapshot instead**.
- A tier you leave out, or leave empty on the page, keeps nothing. The newest snapshot is always kept,
  even when no tier claims it, such as a second snapshot on the same day.
  The next snapshot prunes it.
- In the daily tier, only the first snapshot of each day counts, so extra
  on-demand snapshots don't push nightlies out.
- Periods count back from the newest snapshot, in calendar periods: with
  `12m`, a month with no snapshot is still one of the 12, and with `30`, a
  day with no snapshot is still one of the 30.
- Keepers are the earliest snapshot of each period, so a keeper is known
  the day it is taken. Pruning never removes a keeper inside its window, so
  the earliest file left in a month is that month's true first snapshot.

The default, `30,12m,3y,first`, keeps about 46 files: the first snapshot of
each of the last 30 days (the nightlies), the
first of each of the last 12 months, the first of each of the last 3 years,
and the first ever. At 5 MB a snapshot that is roughly 230 MB.

Pruning runs after each snapshot, on the local directory and the delivery
directory alike, and judges each by its own file names. It governs only
`patchbay-YYYYMMDD-HHMMSS.html` files: `patchbay-latest.html` and
alert-triggered copies (`…-alert.html`) are never pruned by the tiers.

With **Take a snapshot on a critical alert** on, a critical alert takes its own snapshot,
`patchbay-YYYYMMDD-HHMMSS-alert.html`, after the poll that raises it or
escalates it to critical, whether or not the alert is routed to a
transport. A silenced alert never takes one. The wait allows at most
one in that time, whatever raised it, and the keep count keeps the newest
alert snapshots in each directory. The keep count never touches tiered
files, and the tiers never touch alert files. `/snapshots` lists alert
snapshots separately, with the alerts that took each one.

**Settings** refuses numbers it can't use, and patchbay prunes nothing while it
can't read its settings, so a typo never deletes history. `/snapshots` lists the
tier that keeps each file; a file that no tier claims (after you lower a number)
goes with the next snapshot.

## Data sources

Under **Data sources** on **Settings**, select **Add a source**, choose its type under
**Type of source**, and enter its address and credential. The menu lists every type, and
marks the ones that are **already set up**. patchbay supports one source of each type: for
one that's set up, there's no form, and **Edit** opens the one you have. For LibreNMS and
Oxidized that the stack runs, there's nothing to add. patchbay polls the sources you add,
starting with the next poll, and none is required. **Last poll** says how each source's
last poll ended: ok and how long ago, or the error, which has the source's own credential
hidden, with a link to **Ops**. The overview counts the sources that poll well: fresh, and
not failed in the last poll.

**Test connection** tries what you typed without saving it. It signs in and makes one
read, as a poll does, and says what went wrong within about 15 seconds.

patchbay never shows a saved credential again, not even masked, and no page, log,
export, snapshot, or MCP answer contains one. To keep it, leave its inputs empty when
you edit the source. Enter the credential again when you:

- Change the source's address in any way, or phpIPAM's app ID.
- Change the certificate check, unless you turn it on or it was off.
- Change any setting of a plugin except its note, because patchbay can't tell which of
  them decide where the plugin sends the credential.

Otherwise, someone who can edit the sources could have patchbay send the credential to
a server of their own. patchbay doesn't follow redirects for the same reason, so enter
the address that the source finally answers at.

### Managed engines

With the stack file, the monitoring engine (LibreNMS) and the config backup
engine (Oxidized) are *managed*: the stack runs them for patchbay, and each
writes its own file into its own volume, which patchbay mounts read-only: `monitor.json` in `link`
(`/run/patchbay/link`) with the monitoring engine's address and API token, and `config-backup.json`
in `link-config-backup` (`/run/patchbay/link-config-backup`) with the config backup engine's
address (no token).
An engine counts as managed only when its file is valid. patchbay reads the files for
every poll and every page, so it polls both engines with no data source and no
variable, and a new token needs no restart
([ADR-0007](adr/0007-managed-engines.md)).

**Settings**, under **Data sources**, lists a managed engine by its role, with
its address and no credential to enter, and nothing to add, edit, or delete. The
token is not a setting: it appears in no page, export, snapshot, log, MCP answer,
or support bundle. When the file is missing, can't be read, isn't valid, or has
a format that this release doesn't read, patchbay doesn't poll that engine, and
**Settings**, **Ops**, and the poll's log say why.

A data source that you type for LibreNMS or Oxidized is *external*, however it is
named, and takes the place of the managed engine, so patchbay never polls one
engine twice. An install with its own LibreNMS or Oxidized keeps its entry, and
without the stack file's `link` volume nothing is managed. If you moved from the
public stack and your saved LibreNMS entry reaches the built-in engine by its
older name (`http://librenms:8000`), the entry keeps working and **Ops** offers
to switch it to managed. Switching deletes the entry and its saved credential,
and needs sign-in (or `PATCHBAY_OPEN_SOURCE_EDITING`) and sources in the
database; **Keep the source** closes the item and changes nothing. An Oxidized
entry that reaches the built-in engine (`http://oxidized:8888`) is the one
exception to the rule above: the engine is managed all the same, and the entry
stays unused (#357), because the config that patchbay writes for the engine
turns its web listener off. **Ops** says so once, and you can delete the entry
on **Settings**. See [Config history from the engine's
files](#config-history-from-the-engines-files).

### Devices

With a managed monitoring engine, **Settings** has a **Devices** section, and
patchbay owns the device list ([ADR-0007](adr/0007-managed-engines.md)). The list
then outlives the engine: a new host gets its devices back from a backup.

- **SNMP credentials** are named, so many devices can share one. Each is SNMPv2c,
  with a community, or SNMPv3, with a user, a level (`authPriv`, `authNoPriv`, or
  `noAuthNoPriv`, from the most secure to the least; the form starts at `authPriv`),
  and the protocols and passwords that its level uses. The secret
  follows the rules for source credentials: it's encrypted with
  [the key file](#the-key-file), never shown again, left out of exports, and the
  history records only that it was saved. The engine keeps a copy for each device.
  Give it a read-only community or user on each device.
- **Devices** have a name, which the engine calls the device's hostname, an IP
  address, and an SNMP credential. When you add one, patchbay adds it to the engine
  with the address as its IP override, so the engine monitors it by address even
  when DNS is down. The page shows what the engine found, or its error, and saves
  nothing unless the engine took the device. With several credentials, none is
  preselected.
- **Hostname or IP address** (#673) is the field that **Add a device** starts
  with. Select **Look up** or **Add this device**, and patchbay asks DNS and shows
  a name and an address before anything is added: for a hostname, its address; for
  an IP address, the name from reverse DNS, only if that name resolves back to the
  address. With several addresses, you pick one. With none, you type it. A
  hostname in **Address** is looked up too. For a name in other than ASCII letters,
  enter its `xn--` form.
- **Which address gets the credential** (#673): the one that the page showed you
  for this hostname, or that you typed or picked since. On the page that a lookup
  or a refused add shows:
  - Change **Name**, **Address**, or both, and **Add this device** sends what you
    typed. An IP address in **Hostname or IP address** follows **Address**, as if you had
    changed it there. A hostname that you type in **Address**, and an empty
    **Address**, are looked up, and you see the result first.
  - Change **Hostname or IP address**, and it replaces the address. patchbay looks up a
    new hostname and shows you its address before anything is sent. It uses a new IP
    address at once if you typed the name yourself. If patchbay filled the name in, it
    looks up the new name and shows you that first.
  - Change both so that they don't agree (two IP addresses, or an address that DNS
    doesn't give for the new hostname), or pick one address and type another, and
    patchbay sends nothing and asks which one is right. It also asks when you type an
    address, select **Look up**, and DNS gives another one. It asks again until you
    answer or the fields agree. After an answer, you see the form once more before
    you add the device.

  In setup, patchbay does the lookup while you are still on the form (#677), so
  **Add this device** is the only button that you need. An answer changes the address
  that you see and never a box that you are in, and patchbay asks you to submit again in the
  first half second after it, so you don't add an address that you had no time to read.

  An empty **Hostname or IP address** is an error, except on a neighbor's row, which has
  no such field.
- **A wrong SNMP secret** (#683): when the device answers a ping and not SNMP, the
  form takes a new secret for the credential, and patchbay saves it and tries again.
  The new secret stays saved also if the device doesn't answer to it either. For
  SNMPv3, a password that you leave empty stays as saved.
  patchbay shows no saved secret. When another device uses the credential, only **Change
  secret** changes it, because the engine checks each of those devices first.
- **A device that gives no details** (#695): LibreNMS takes any SNMP answer as one,
  also an error such as the one for an SNMPv3 level that is too low. When a device
  gives no system name, no description, and no type, patchbay keeps it, and says so
  where you added it and on **Settings** under **Devices**, with the likely cause: the
  level, or what the user or the community may read. If no saved credential has the
  right level, add one. Then select **Edit** on the device and pick it. In setup, which
  has no **Edit**, select **Delete it and add it again**: patchbay asks before it
  deletes, and then shows the add form with the name, the address, and the credential
  that it had filled in. If you correct the access on the device instead, the message goes
  away after the engine's next discovery, up to about an hour later. A few devices give no more: you can leave those.
- **Two devices with one system name** (#695): the engine refuses a second device that
  gives the same system name (SNMP `sysName`), as two new switches with their factory
  name do. The page says which device has the name. Change the system name on the new
  switch, usually its hostname setting, and add it again.
- **A lookup** adds and saves nothing, and sends nothing to the device. It takes a
  signed-in session, waits at most 3 seconds, and always asks DNS again. At most
  four run at a time, and one of those is kept for **Look up**. It asks the resolver
  of the patchbay container, so a short name such as `sw2` resolves only with a
  search domain there. patchbay offers at most eight addresses. It never fills in,
  and refuses when you type it, a loopback, link-local, multicast, or reserved
  address, or one in `0.0.0.0/8`. It never fills in an IPv6 address that stands for
  an IPv4 one (6to4, Teredo, or NAT64), but takes one that you type. It doesn't
  look up the names of the stack's own containers, such as `monitor`: enter the
  device's full name or its address.
- **An internet address** takes a yes (#673): before patchbay sends an SNMP
  credential to one, or a config backup login's password to one that no saved
  password goes to yet, you select a box that names the address. This holds for
  **Add a device**, a row's **Edit**, and the Logins form, in setup too, however the
  address got there, and for a saved password as for one that you enter. The first
  password of a login goes to every device that uses the login, not only to the one on the form, so the form has a box for each of them that
  is on the internet. `patchbay settings import` and a first start from a settings
  file don't ask: your file names each address. A 6to4, Teredo, or NAT64 address
  counts as one, because it can lead to any IPv4 address. `100.64.0.0/10`, which
  carriers and VPNs use inside their own networks, counts as private.
- **Edit** (#748) on a device's row changes its name, its SNMP credential, its config
  backup login and model, and its note in one form. patchbay applies only what you
  changed. For the name, see [Rename a device](#rename-a-device).
  - **Another SNMP credential:** the engine first checks that the device answers with
    it, and only then changes the device, which keeps its graphs, event log, and alert
    history. The two credentials can have different versions. Devices that
    share the old credential keep it.
  - **If the device doesn't answer,** or answers only with an error, nothing changes, the login and the note
    included. The page gives the engine's reason and keeps what you picked. The
    device must answer also while its polling is paused.
  - **The check** usually takes about 10 seconds. If it takes longer than about two minutes,
    the page says so: patchbay finishes the credential change by itself, and
    **Settings** shows how it ended. The login and the note aren't
    saved then, so save them again after that.
  - **If the device's address changed** after you opened the form, as when someone deleted
    the device and added it again, nothing is saved. The page names the new address,
    and you save again if it is right. The engine also refuses to send the credential,
    and the page says so, if it polls the device at another address than the one on
    Settings, as when its IP override was changed.
  - **One change runs at a time,** counting **Change secret**. While one runs, you can't
    delete the credential that the device is getting. If you delete the device, its
    change is dropped.
  - **An engine image from an older release** refuses the change, and the page says to
    update the whole stack.
- **Deleting** a device asks first, because the engine deletes its graphs, ports,
  event log, and alert history with it. patchbay then deletes it from the engine and
  from its list, with its config backup login and the
  [role that you chose](#device-roles), if it has them.
- **Restore:** at each poll, patchbay adds again each device on its list that the
  engine lacks, as on a new host after a restore. A device that the engine refuses
  waits an hour before the poller's next try, and **Settings** shows the engine's answer
  and when that is. To try at once, poll from **Ops** (all sources or LibreNMS) or run
  `patchbay poll`.
  A device whose polling is paused comes back paused.
- **Config backup:** the add form, and **Edit** on a device's row, pick the device's
  config backup login and its Oxidized model. A saved login takes no password (#746):
  patchbay uses the saved one, and the enable password when the login has one, for this
  device too. A device can also wait for the password, because an import gave it the
  login or another address. Its form says so, and saving the form sends the password
  there. Nothing else that you change does, except a new password on
  [Config backup logins](#config-backup-logins). Only when the login has no password
  that patchbay can read does the form ask for one. What you enter then becomes the
  password for every device that uses the login, and the form names them.
  **New login...** makes a login, with its user name, password, and optional enable
  password, and gives it to the device in the same save. A new model needs no
  password, and neither does taking the login away, which keeps the history of the
  device's backups on **Configs**. One row is open at a time: opening another drops
  what you typed.
- **Pause** (#552): each row has two switches. **Monitoring** pauses the engine's
  polling of the device with the engine's own disable flag, so the engine keeps
  the device, its graphs, and its history, and raises no alert for it. **Config
  backup** leaves the device out of the config backup engine's device list and
  keeps its login, so resuming needs no password. Each takes effect at once, and
  the row says since when it is paused. If someone turns polling back on in the
  engine itself, or pauses it there, the row says so, and patchbay doesn't change
  it back. The rail counts a device whose polling is paused under **paused**, not
  **down**, and the pages say "paused", not "disabled".

- **Change secret** gives a credential a new secret (#415). For a credential that
  devices use, the engine checks each of those devices over SNMP with the new
  secret first, and only when every one gives a valid answer does it change the secret, for all
  of them at once. Each device keeps its graphs and history. patchbay saves the new
  secret only after the engine says it's done, and the page waits for that, which
  can take a minute or two. If a device doesn't answer, or answers only with an error such as
  `authorizationError`, nothing changes, in the engine or in patchbay, and **Settings** shows the engine's reason. So give the
  devices the new secret first, or let them take both for a while. For SNMPv3, a
  password that you leave empty stays as saved. One change runs
  at a time, and meanwhile **Settings** adds no device with that credential. A
  credential that no device uses saves the new secret at once. The history records
  that a change was asked for and how it ended, never a value.

When the engine can't reach a device that you add, the page names the address and
the SNMP credential that were tried, and says which check failed. **Didn't answer
a ping**: check the address, that the device is on, and that nothing drops ping
from the patchbay host; the engine didn't try SNMP. **Answered a ping, but not
SNMP**: check that SNMP is on, that the community, or the user, level, and
passwords, match, and that the device's SNMP access list allows the patchbay
host. For any other refusal, the page shows the engine's own words.

The scope is add, edit, delete, pause, and credentials. Everything else about a device
stays in the engine. A device's address never changes: to change it, delete the
device and add it again, which deletes its graphs and history. A credential's version, user, level, and protocols
never change: to change those, add a new credential. One that devices use can't be
deleted. `patchbay settings import` doesn't change the secret of a credential that
devices use: use **Change secret**. Devices that you added in the engine yourself
stay there, and **Settings** offers to [adopt them](#adopt-devices).

Changes need a signed-in session. `PATCHBAY_OPEN_SOURCE_EDITING` doesn't open them.
With a LibreNMS that you run yourself, the section is read-only, and patchbay writes
nothing to it. patchbay itself never connects to a device: the engine does.

**Discovered neighbors** (the first part of the Devices section) lists devices that
your switches hear over LLDP or CDP (or that UniFi reports) and that match no device patchbay knows. It reads only what
earlier polls stored; patchbay scans nothing and sends nothing to a neighbor (for an
address, it may ask DNS, as below). A
neighbor is known when it matches a device by name (case ignored, with or without its
domain), by any address patchbay holds for the device (ports, the engine's list, the
Settings list, and what ARP, DHCP, and IPAM tie to its name or MACs), or by a MAC of
one of its ports. A neighbor that no switch has reported for 7 days drops off. Each row
adds the neighbor through the same add route as **Add a device**, or dismisses it. A
dismissal lives in the database (the `neighbor_dismissals` table), so a restart and a
backup keep it, and **Show again** undoes it. With a LibreNMS that you run yourself,
the list is read-only.

A row's address comes from what patchbay already stored: the neighbor's own
address, or the one that IPAM, ARP, or DHCP ties to its name or MAC. An internet
address among those is shown on the row, not filled in, because a device on your
network can report any address. Where there is none, **Settings** and the setup wizard ask DNS for the name, for at most two
seconds for the whole list, and keep each answer for five minutes. If DNS doesn't
answer in that time, the list doesn't ask again for two minutes. An address
that DNS gave is marked **from DNS**. patchbay fills it in only when DNS gives one
address that isn't on the internet, because a device can give itself any name.
Otherwise, select **Look up** on the row to see what DNS answers. A row that says
it **may be the same device** as another was heard on the same port: the two have
one address, or one was heard over LLDP and the other over CDP, and their far-end
ports don't differ. A phone and a device behind it don't count. If they are one
device, add only one. patchbay merges nothing on that guess. For a VMware ESXi
host, the row also suggests the [vSphere data source](#data-sources).

Some switches pass CDP on instead of stopping it, so the next switch hears devices
that aren't plugged into it. LLDP isn't passed on that way. Where LLDP names a switch
on a port, a device heard there only over CDP shows as **behind** that switch, and
patchbay draws no cable for it on that port. A port that hears only CDP stays as it is,
because nothing says which device is direct.

This is only for neighbors that nothing monitors. The neighbor stays in the list when you
add the switch that it is behind. If its far-end port can be the same as that switch's
(`Gi0/1` and `gigabitEthernet 1/0/1`), it can also be the switch itself under another name.
Before you add the switch, both keep their cable. After, the neighbor shows as behind the
switch. If it is the only one on the port that can be the switch, no switch reports a cable
to it elsewhere, and it isn't a phone or an ESXi host, its row says so.

If patchbay is wrong about a neighbor, add its cable on **Settings**. That works only while
nothing monitors the switch that patchbay takes to be in between. A port has one cable, so
once a monitored switch is heard on it, that one wins, and **Settings** reports the conflict.

The Topology map draws each neighbor in the list that has a cable as a dotted "not
monitored" node, with the cable that the switch reports. One that is only behind another
switch has no cable, so it is in the list but not on the map. A node's status is
`unmonitored`, never up or down, because nothing polls it. Click it for the panel, which
links to its row here. A dismissed neighbor isn't drawn, and once you add the neighbor, the
map draws it as the device it is. The snapshot export draws the same nodes, and the MCP
`links` tool lists their cables with the status `unmonitored`.

In [the settings file](#the-settings-file), a credential can name the environment
variables that `patchbay settings import` reads its secret from. A name can't start
with `PATCHBAY_` or be a data source's variable:

```toml
[[snmp_credentials]]
name = "switches"
version = "v2c"
community_env = "SWITCH_COMMUNITY"

[[snmp_credentials]]
name = "core"
version = "v3"
user = "monitor"
level = "authPriv"
auth_protocol = "SHA"
privacy_protocol = "AES"
auth_password_env = "CORE_SNMP_AUTH_PASSWORD"
privacy_password_env = "CORE_SNMP_PRIVACY_PASSWORD"

[[devices]]
name = "sw1.example.net"
address = "192.0.2.10"
snmp = "switches"
# polling = "paused"   # while its polling is paused on Settings
```

Only `patchbay settings import` and the first start take devices and SNMP
credentials from a file. The **Settings file** section doesn't offer them. A file
that doesn't mention them leaves them alone. The import adds a device to patchbay's
list, and the next poll adds it to the engine. A device that the file removes leaves
patchbay's list, and the engine keeps it. A new secret for a credential that devices
use makes the import refuse the whole file.

The import reads each secret from the variable that `community_env`,
`auth_password_env`, or `privacy_password_env` names. The name must end in
`_PASSWORD`, `_SECRET`, or `_COMMUNITY`, and can't be one of patchbay's own variables.

#### Rename a device

To rename a device (#747), such as `sw1` to `sw1.example.net`, select **Edit** on its row
and change **Name**. The monitoring engine renames the device and keeps its graphs, event
log, and alert history. patchbay then uses the new name everywhere: on the maps, in cables,
silences, and expected tunnels, and for its config backup login, which keeps its password.
If the device reports a system name over SNMP, the maps go on showing it by that one.

- **Config backups** use the new name from the next one on. **Configs** shows the earlier
  ones, under the old name, as part of the device's history. patchbay doesn't change the
  engine's repository. The first backup under the new name can show no differences.
- **If the engine refuses**, nothing changes, and the page says why. If it doesn't answer,
  the page says so, and the next poll finds out which name the device has and finishes the
  rename. Until then, you can't change the device.
- **The address** stays. If the device has no IP override in the engine, as one that you
  adopted can, patchbay first sets the override to the device's address on **Settings**, so
  that the engine doesn't look for the device at the new name's DNS address. It does that for a
  device marked **Don't pin** too, and with pinning `off`. If the engine doesn't take the
  override, or polls the device at another address now, nothing is renamed. Pinning
  doesn't move a renamed device to another address, even on `follow`. Once DNS has the
  device's address for the new name, `follow` follows DNS for it again.
- **A new name and another SNMP credential** take two saves. A rename also waits while the
  engine works on a change of the device's credential, and for up to 30 seconds while
  patchbay polls.
- **A name that another device has or had** is refused, in any case and with or without its
  domain. The device can take back a name that it had itself. So is a name that the engine
  can't have: one with more than 128 characters, or with a part that starts with an
  underscore.
- **An SSH host key that you confirmed** with **Forget key**, and that the config backup engine
  hasn't recorded yet, holds a rename back: the engine knows the key by the device's name.
- **After you restore a backup from before the rename**, patchbay has the old name, and the
  engine has the new one. Rename the device to the engine's name again. If the engine has it
  at the same IP override, patchbay takes it over.

A new device can't take an earlier name of another one, because the two would share one config
history. To use the name anyway, as for a switch that replaces the renamed one, free it:

1. Run `patchbay settings export FILE`.
2. In the renamed device's `[[devices]]` entry in that file, set `was = []`.
3. Run `patchbay settings import FILE`.

The renamed device then no longer shows its config history from before the rename. The
device that takes the name does. An import of a file whose entry has no `was` keeps the
earlier names.

### Device roles

patchbay works out what a device is from what its sources say. LibreNMS doesn't
recognize every switch, and a device without a role isn't on the map as a device,
raises no alert when it goes down, and is on **Overview** under **Other monitored
devices**. Choose its role there, on the device's own page, or in **Settings >
Devices > Device roles**: switch, router, firewall, access point, or hypervisor.

- Your choice wins over the role that patchbay works out, on every page, in the
  alerts, and in the MCP tools. No poll changes it. It applies when you save it, and
  from then on the device alerts when it goes down. One that was down already usually
  alerts at the next poll. Hosts that patchbay
  places from a new switch's MAC table appear with the next poll.
- To go back to automatic, delete the entry. The device gets the role that patchbay
  works out right away. If patchbay has a second record of the same device, that one's
  role comes back with the next poll.
- Database backups and the exported settings file keep your choices. Nothing in LibreNMS changes, so a
  new monitoring engine loses nothing.
- An entry names a device, by any name that patchbay knows it by. If two entries
  reach one device, the last one counts.
- A device that a source stops listing keeps its role, and gets it again when it
  comes back. If a device gets a new name, its entry has no device, and the device loses
  the role and its alerts. **Overview** then says "1 chosen role has no device" and links
  to the entry: change the name there. It says that only while every data source answers.
  Deleting a device on **Settings** deletes the role that you chose for it too. **Delete it
  and add it again** keeps it.
- If one device is in patchbay twice, under two names, only one record can have a
  role. With two, the device is on the map, and alerts, twice. So the second record says
  **same device as** the first, with a link, where another device has **choose**. If you
  chose a role for it in Settings, its entry there has a warning.
  [Device roles for collectors](collectors.md#device-roles) says what to do instead.

### Config backup logins

**Settings** has **Config backup logins**: the login that the config backup
engine signs in to a device with, to read its config. A login has a name, a
user name, a password, and optionally an enable password, and any number of
devices use it. Each device that uses a login also has its Oxidized model,
such as `ios` or `procurve` ([how to choose it](#choose-an-oxidized-model)). Use a
read-only account. This page is where you
change a login's name, user name, password, and enable password, or delete it. A
new password replaces the old one for every device that uses the login, also one
that waits for it at a new address: the form lists them. A new name must differ
from the other logins' names in more than case. You pick
a device's login on [Devices](#devices), when you add it or with **Edit**, and can
make a new login there too. To give a new login to several devices and enter its
password once, open **Give it to devices now** in **Add a login**. The **Devices**
column links each device to its row there, and says which ones are paused. A
device whose backups are paused (`paused = true` in its `[[device_logins]]`
entry) stays out of the engine's list and keeps its login.

A login's password follows the rules of a source's credential: patchbay
encrypts it with [the key file](#the-key-file), never shows it again, leaves it
out of exports, and records only that it changed, and which devices it was
given to. It goes only to the devices, at the addresses, that it was saved for.
When you give the login another device or a new name on **Settings**, you don't
enter it again. An [import](#the-settings-file) that does either never sends the
saved password further: a device waits, and a renamed login has no password.
patchbay leaves such a device out of the engine's list, and **Settings** and the
poll's log say why. If the key file is missing or is another one, patchbay can't
read the password, and the forms ask for it. Changing a login takes a signed-in session: `PATCHBAY_OPEN_SOURCE_EDITING` doesn't open
it.

For the managed config backup engine, patchbay writes the engine's device list
(`router.db`) and its config (`config`) into the engine's folder, the `configs`
volume that the stack file mounts in patchbay at `/run/patchbay/configs`. Each
poll writes them when they change, and so does **Settings** right after a
change. The list has each device's name, address, model, user name, and
password, so Oxidized connects by address and keeps backing up while DNS is
down. The config names no secret. Both files are mode 0440 in the engine's
group, so only the engine's user and patchbay can read them. The engine picks
up a change by itself within a few seconds, and tries each device whose login,
model, or address changed again within a minute or so. It usually tries one device
at a time, so while other devices wait, that can take five minutes or more. While the list has no device, the
engine stops Oxidized and waits, instead of restarting it in a loop.

##### When a backup fails

**Configs**, **Settings** > **Devices**, **Ops**, and setup say why a device has
no good backup, with a link to what to fix. A device says **backed up** only
once its last backup succeeded since its login, model, or address last changed, and **waiting for its first backup** before its
first try. When a device has waited two minutes and no try of any device has
ended, **Configs**, **Settings** > **Devices**, and setup say that **the backup is
taking longer than usual**: its model may be wrong, though a slow device can take
that long too. While more than one device waits, they say that **one is taking
long**, because patchbay can't tell which. Setup offers the model to change right
there.

| What it says | What to check |
|---|---|
| The device refused the login | The login's user name and password, and that the device accepts a password over SSH: some take only a key, or only the keyboard-interactive method. |
| The engine signed in, and then the device stopped answering | The enable password, then the model. Oxidized can't tell a refused enable password from a wrong model or a slow device. |
| The engine signed in, but didn't recognize the device's prompt | The model. |
| The engine has no such model | The model. |
| The backup took too long, and the engine stopped it | The model. A very slow device also does this: the engine stops a try after five minutes. |
| The device refused the connection on port 22, or the engine couldn't reach it | That the device is on, that SSH is on, and the address. |
| The device didn't answer in time | The same, and any firewall between them. |
| Its SSH host key changed | The new key, under [SSH host keys](#ssh-host-keys). |
| The device closed the connection | Its limit on sessions, then the login: the device didn't say which. |

For any other error, patchbay says that it doesn't know the reason, and names the
kind of error. The engine's log has more. For an Oxidized that you run yourself,
patchbay knows only that a run failed.

When you correct a login, a model, or an address, the engine tries only the
devices that the change affects, once, without a restart. A login that a device
refuses is tried again only at the engine's hourly round, after your next
change, or when Oxidized starts, which tries every device once. So a switch that
locks an account after a few refused logins is less likely to lock this one.

There's one exception: a device that Oxidized is backing up at the moment that
the list changes. Oxidized loses track of that run, and backs the device up once
more after it.

##### Which files patchbay writes

patchbay writes these files only for the engine that the stack runs, and only
files that it wrote itself: each starts with the line
`# patchbay: managed file, format 1`. A `config` or `router.db` that you wrote
stays as it is, and keeps working: **Settings** says so, and lists the
devices that the engine backs up, by the names that its web API gave the last
poll. The backup switches on **Devices** take effect only after the switch to
patchbay's files. To have patchbay write them, [switch to patchbay's files](#switch-from-your-own-files), or move
both files out of the engine's folder. Toward an Oxidized of your own,
patchbay writes nothing.

#### Switch from your own files

patchbay doesn't read a `config` or `router.db` that you wrote, so it can't
take the devices from them: you add them on **Settings** yourself.

1. Under **Devices**, add each device with its login and model, or
   [adopt it](#adopt-devices) from the monitoring engine and then select **Give it
   a login**. **New login...** makes the login there. For one login on many devices,
   add the devices first, and then add the login under **Config backup logins** with
   **Give it to devices now**. `patchbay settings import` can add them too.
2. Under **Config backup logins**, select **Review the switch to patchbay's
   files**. The review lists the devices that patchbay's list would have, and
   changes nothing. A device of your `router.db` that isn't on it stops being
   backed up.
3. Select **Switch**.

patchbay then keeps a copy of each of your files beside it,
`router.db.hand-written-<time>` and `config.hand-written-<time>`, mode 0440 in
the engine's group, and writes its own in their place. It copies your files
without reading what they say, and never deletes the copies: remove them
yourself when you no longer need them, since they can hold passwords. If it
can't write the files then, each poll in the next week tries again, and still
keeps the copies first. patchbay's config replaces yours, so settings in yours
beyond the device list, such as per-model settings, groups, or another
interval, don't carry over, and if yours keeps the config history in another
folder, **Configs** starts a new history. patchbay's config also turns off
Oxidized's web listener, as
[Config history from the engine's files](#config-history-from-the-engines-files)
says: anything else that used Oxidized's web pages or API loses them. The
switch takes a signed-in session, like every change to logins.

#### Enable passwords

A login's enable password is for devices whose config takes privileged mode:
the engine enters it with `enable` after it signs in. It's optional, and it
follows the password's rules: encrypted with the key file, never shown again,
left out of exports, recorded in the history without the secret, and sent
to the same devices. Deleting the login's password deletes it too. A form
that doesn't post it, and an import that doesn't set its variable, keep the
saved one.

The list carries it in a sixth field, which Oxidized reads into the node's
`enable` variable, where every Oxidized model with privileged mode looks for
it (IronWare, IOS, and the rest). A device without one gets `nil`, which
Oxidized reads as no value. Oxidized's web API shows each node's variables,
so patchbay writes an enable password only into the list that goes with its
own config, which turns that API off: it writes both files or neither, and
only while both are its own. No API then serves the enable password. Who can
read it is who can read the list: the engine's user (uid 30000), patchbay's
`patchbay` and `poller` containers (uid 10001, in the engine's group), and
anyone who can read the `configs` volume on the host, root included. patchbay
reads the list itself only to show devices on **Configs**, and drops every
field after the model as it reads.

`patchbay settings import` reads the enable password from the variable that
the login's `enable_env` names, under the same rule as `password_env`: the
name ends in `_PASSWORD`, `_SECRET`, or `_COMMUNITY`, and isn't one of
patchbay's own variables.

```toml
[[logins]]
name = "switches"
user = "backup"
password_env = "SWITCH_BACKUP_PASSWORD"
enable_env = "SWITCH_ENABLE_SECRET"
```

**With the `linuxgeneric` model, an enable password runs `su -`.** Oxidized
enters the enable password at `su -` after it signs in. On a Linux host whose
root account is locked, `su -` fails, and the backup times out. Give such
hosts a login without an enable password.

#### Legacy SSH algorithms

The managed engine reaches devices that offer only legacy SSH algorithms,
such as the key exchange `diffie-hellman-group1-sha1`, the cipher
`aes256-cbc`, and an `ssh-rsa` host key, without any settings. Oxidized adds
every algorithm that its SSH library supports to the ones it offers, legacy
ones included, so the device and the engine settle on one that they share.
The engine's host key check uses the same algorithms (see
[SSH host keys](#ssh-host-keys)).

#### SSH host keys

Oxidized can check each device's SSH host key against the keys that it has
on file (`secure: true`), but it can't record a key on first contact. So the
managed engine records them itself (#425): for each device in patchbay's
list that has no recorded key, it runs a key exchange with Oxidized's own
SSH library, with the same algorithms, legacy ones included (such as
`diffie-hellman-group1-sha1`, `aes256-cbc`, and an `ssh-rsa` host key). The
exchange sends no login and no command. The engine records the key in its
own volume, `hostkeys/known_hosts` in the `configs` volume, and the config
that patchbay writes has Oxidized check it. patchbay itself never contacts a
device.

- **A device without a recorded key gets no login and no backup.** The
  engine keeps it out of Oxidized's list until it has the key, and asks it
  again every minute. **Settings** and the poll's log say why, as for a
  device that doesn't answer on port 22, or whose SSH algorithms Oxidized's
  library doesn't share: Oxidized couldn't back such a device up either.
- **A device that presents another key is refused** before the engine sends
  its login. **Settings** and the poll's log name the device and the
  fingerprint that it presented.
- **The first key is trusted as it comes**, so add devices from a network
  that you trust, and compare the fingerprints on **Settings** with the
  devices' own (`show ip ssh`, `show crypto key mypubkey`, and the like).
- **A device whose model Oxidized hasn't got gets no login and no backup**,
  and the engine doesn't ask it for its key: for such a model, Oxidized
  writes the device's whole entry, password and enable password included, to
  its log. The engine's models are the ones that its Oxidized loads, with
  Oxidized's aliases `cisco`, `juniper`, and `yunshan`, and each
  `model/<name>.rb` in the engine's folder that Oxidized's loader takes: the
  file must load and define a model class with the file's name, in any case,
  such as `class Mymodel < Oxidized::Model` for `mymodel.rb`. A file that
  replaces one of Oxidized's own models, such as `model/ios.rb`, must be a
  plain file that loads, or that model and its aliases (`cisco`, for `ios`)
  don't count.
  **Settings** marks each device whose
  model isn't one of them, and the poll's log names the device. The
  engine's log says when it leaves a device out because the loader doesn't
  take its model's file.

**Settings**, under **Config backup logins**, shows each device's recorded
key as its SHA-256 fingerprint, as `ssh-keygen -l` writes it. After you
replace a device or its key, **Forget key** has the engine remove the key
that it recorded for the device's address; it then records the key that
the device presents next and backs the device up within a minute or so. Forgetting a key takes a signed-in
session, and the history records it.

patchbay also remembers the fingerprints that it saw the engine record, for
each device and address, in its database (#460). If the engine loses its
`hostkeys/` folder, as after a restore or a recreated volume, it trusts the
key that each device presents next. When that key isn't the one that
patchbay saw before, **Settings** and the poll's log say that the key
changed without a forget request, with both fingerprints. Oxidized sends
that device its login, so compare the new fingerprint with the device's
own.

Where **Settings** shows a fingerprint with a device's warning (the key that
Oxidized refused, the key that changed without a forget request, or a key
that the engine declined), **Forget key** confirms that fingerprint: the
engine then records a key for the device only if its fingerprint is that
one, so nothing else is trusted in the minute before the engine asks the
device again. A device that presents another key gets no login, and
**Settings** names the key that it presented. **Forget key** on a device
without a warning works as before: the engine trusts the next key. Forgetting
the key is the one way to clear a warning, so every key that the engine
records after one went through that check. patchbay asks through the engine's own
`requests-config-backup` volume, which the stack file of this release mounts
read-only in the engine (see [What the engines share with patchbay](stack-internals.md#what-the-engines-share-with-patchbay)).

Toward a `config` that you wrote yourself, nothing changes: Oxidized checks
host keys only if your config says `secure: true`, against
`~/.ssh/known_hosts` in the container and the engine's file, and the engine
records keys only for a list that patchbay wrote.

The engine also picks up a `config` or `router.db` that you wrote yourself, in
the same way: a changed list reloads Oxidized, and a changed config restarts
it.

#### Choose an Oxidized model

The model tells the config backup engine, Oxidized, how to sign in to a device and
which commands print its config. A wrong one fails, or saves something that isn't the
config. It names the software, not the hardware: `ios` for a Cisco Catalyst with IOS,
`iosxe` for one with IOS XE, `ironware` for a Ruckus or Brocade ICX or FastIron.

patchbay fills the model in for a device once the monitoring engine has detected its
operating system, on **Settings** and in setup, when that system has one matching model.
You can change it. The box stays empty for a system whose name covers products that take
different models, such as `powerconnect`. Then look the device up in
[Oxidized's list of supported systems](https://github.com/ytti/oxidized/blob/master/docs/Supported-OS-Types.md),
and enter the name in its **oxidized model** column.

With `netgear` or `tplink`, the login must sign in straight at a prompt that
ends in `#`. If it doesn't, set an [enable password](#enable-passwords) on the
switch and on the login. Otherwise the backup can look fine and hold only an
error message.

### Config history from the engine's files

Oxidized's web API has no authentication: anything that reaches its port can
read every config. So the config that patchbay writes for the managed engine
turns the web listener off, and patchbay reads what the API served from the
`configs` volume instead (#357):

- the device list from `router.db`, which patchbay wrote. patchbay keeps only
  each device's name, address, and model from it.
- each device's last run from `status/`, where a hook in the engine's image
  records the run's status and end after each device's run, and the error's
  class, such as a refused SSH host key.
- each device's recorded SSH host key from `hostkeys/`.
- the versions and the config text from Oxidized's git repository,
  `repo/configs.git`.

**Configs**, the VLANs that patchbay parses from configs, the snapshot, the
engine's row on **Ops**, and the MCP config tools show what they show from the
web API, with the same redaction. Until a device's first run after the engine
starts, it shows the model as the list names it, such as `ios`, where the
web API names Oxidized's class for it, such as `IOS`. patchbay parses config
text in memory and stores none of it.

patchbay reads the repository with [dulwich](https://www.dulwich.io/), a git
library in Python, and never writes to it: it runs no `git` program, reads
no index, takes no lock, and never fetches, packs, or collects garbage. The
volume is the engine's, and patchbay reads it as a member of the engine's
group (30000); the engine makes its repository readable by that group at
each start. patchbay reads one config the way it reads a web answer, with
the same limits: 10 MB for a page or an MCP answer, and 50 MB for the poll.
It checks the size in the object's header before it inflates anything, and
stops inflating one byte past that size, so a damaged or crafted object
can't make it read more. Commits and trees are read the same way, with
limits of 1 MB for a commit and 4 MB for a tree. patchbay walks the history
from its newest commit along the line that Oxidized writes, and one walk
reads at most 50,000 commits, 200,000 objects, and 2 GB. It stops at a merge,
which Oxidized never makes. When a walk stops short, **Configs** and each
device's page say why, and the MCP `config_changes` tool sets `truncated`.
patchbay keeps the first 4 KiB of each commit's message. A repository that is missing, or has no commit,
after a device's successful run is a problem on **Configs** and **Ops**, not
an empty history.

Until patchbay writes the engine's config, patchbay reads the engine through
its web API, at the address in the link file.

The engine keeps its web listener in two cases, and patchbay reads it
through the web API as before: an engine with a `config` that you wrote, and
an Oxidized that you run yourself. A saved Oxidized source that points at
the stack's engine by one of its names, such as `http://oxidized:8888`,
doesn't take the managed engine's place: patchbay reads the managed engine,
the source stays unused on **Settings**, and **Ops** says so once.

### Adopt devices

An install from before 0.38.0 has its devices in the monitoring engine. Under
**Devices**, **Settings** lists the devices that the engine has and patchbay's
list doesn't, and offers to adopt them, so that the list outlives the engine
and a restore adds them again. Adoption is an offer: if you decline, the
install keeps working as it does. **Ops** offers it once after the upgrade;
dismissing that is final.

Each adoption has a review, which changes nothing. Its form, once you confirm,
saves. A device that patchbay has already, by name (case ignored, with or
without the domain) or by address, is never added again. Adoption takes a
signed-in session, like every change to devices.

The monitoring engine is the one that the stack runs or a LibreNMS that you
run yourself, and the list comes from the last poll. The review reads the
engine's device list again, with one read through its API, for the SNMP
credentials. Devices that share a credential share one named credential, which
you can name, or give the name of a credential that patchbay has. Where the
engine doesn't return a secret (it returns them only to an admin token), the
review asks for it, once for each credential. Adoption writes nothing to the
engine: the devices are there already. Adoption changes nothing in a LibreNMS that
you run yourself. (Pinning devices to their DNS addresses does, and is on by
default: see [Least privilege per source](#least-privilege-per-source).) If you
move to the stack's engine, patchbay adds the adopted devices to it. A device that the engine checks by ping only,
or over SNMP v1, can't be adopted.

patchbay doesn't adopt devices from a `router.db` that you wrote for the config
backup engine. That engine keeps working with your files as it is. To move it
to patchbay's files, add the devices and their logins on **Settings**, and then
[switch](#switch-from-your-own-files).

### Limits for a slow or very large answer

A source that answers too slowly, or with too much data, fails its poll. It keeps the data
from its last good poll, and patchbay goes on with the next source. **Ops** and the poll
log name the source and the limit, such as
`[fail] oxidized: no complete answer within 60 seconds`. You can't change these limits:

| During a poll | Limit |
|---|---|
| One complete answer | 60 seconds |
| Everything from one source | 10 minutes |
| The size of one answer, uncompressed | 50 MB, or 20 MB from vCenter |
| The size of all answers from one source, uncompressed | 100 MB |

If a source still doesn't finish within 20 minutes, which only a [plugin](collectors.md)
should ever do, that poll ends, and the poller starts the next one at once. It leaves that source
out for an hour, and **Ops** shows it as failed. To try it sooner, run
`patchbay poll --source NAME`. **Ops** leaves the source out too, even when you poll it alone.

A poll that you start on **Ops** has no such limit: it runs in the web service, which must not
end. If a source hangs there, the poller can't poll until you restart the web service.

If only the ports of one LibreNMS device are over a limit for one answer, LibreNMS doesn't
fail: patchbay keeps that device's ports from the last good poll, and the poll log says so.

If a source sends nothing at all for 15 to 30 seconds, it fails then. **Configs**, graphs,
and snapshots wait at most 5 to 30 seconds for each answer, which can have up to 10 MB.

### Who can edit data sources

| Sign-in | Data sources |
|---|---|
| On: `PATCHBAY_AUTH` is `password` or `oidc`, or it's unset and a password is set | Anyone who signs in can edit them |
| Off: `PATCHBAY_AUTH` is `none`, or it's unset and no password is set | Read-only on **Settings** |
| Off, and `PATCHBAY_OPEN_SOURCE_EDITING` is `on` in the env file | Anyone who can open patchbay can edit them, and **Settings** says so. Use this only if you trust everyone on the network, or if a proxy in front of patchbay handles sign-in |

Restart both services after you change either variable. With the override, also set
[`PATCHBAY_ALLOWED_HOSTS`](#allowed-hosts). Without it, a web page you visit can edit the
sources through your browser.

**Until you first turn on sign-in or the override, the env file owns your sources.**
Set them with the variables in this table. A poll uses a change to the file from its
next run.

| Source | Variables in the env file |
|---|---|
| LibreNMS | `LIBRENMS_URL`, `LIBRENMS_TOKEN` |
| Oxidized | `OXIDIZED_URL` (its REST API, such as `http://host:8888`) |
| phpIPAM | `IPAM_URL`, `IPAM_APP_ID`, `IPAM_TOKEN` |
| UniFi Network app | `UNIFI_URL`, `UNIFI_USER`, `UNIFI_PASS` — see [UniFi controllers](#unifi-controllers) |
| OPNsense | `OPNSENSE_HOST`, `OPNSENSE_API_KEY`, `OPNSENSE_API_SECRET` — see [OPNsense privileges](#opnsense-api-user-privileges) |
| pfSense | `PFSENSE_HOST`, `PFSENSE_API_KEY` — requires the [pfSense REST API package](#pfsense-rest-api-package) |
| vSphere | `VSPHERE_HOST`, `VSPHERE_USER`, `VSPHERE_PASS`, optional `VSPHERE_TLS_VERIFY` (its own certificate check: `1`, `0`, or a CA bundle path) |

**The first start with sign-in or the override on moves them to the database, once.**
You don't need to do anything, and polling continues. From then on:

- The database owns the sources for good. If you turn sign-in and the override off
  again, patchbay keeps polling the sources in the database, and **Settings** shows
  them read-only.
- The source lines in the env file no longer do anything, except that `patchbay
  settings import` takes credentials from them. **Settings** and the startup log list
  them. Delete them, so the credentials don't stay in a text file.

If the env file has no sources, the database takes over when you add or import the first
one.

The web service and the poller each have their own environment, so each one notes which
sources it has there, at every start and poll. A service moves your sources only if it can
move every source that is noted. Otherwise they all stay in the env file and work as
before, and **Settings** and the log say why. An engine that the stack file runs isn't
noted, unless you also set its variables. A `patchbay poll` that you or a timer run notes
its sources too.

- **The service doesn't have a source's variables,** as when compose gives them only to the
  poller with `environment:`. Give both services the same variables. If only the poller has
  sources, you can give it the sign-in variable or the override instead, and it moves them
  when it starts.
- **A value can't be moved,** such as an address with a `?` in it. Fix the line in the env
  file.
- **You removed a source's variables,** and a service that had them still runs. Restart both
  services. For a source that only a `patchbay poll` of your own had, run that command again.
  `patchbay restore` keeps what the backup notes, because a backup is usually from the same
  host. A [restore from the setup
  page](deployment.md#restore-on-a-new-host-from-the-setup-page) takes the new host's notes instead.

If you don't need the sources that **Settings** names anymore, select the **Go on without**
button there. Meanwhile, you can still set up a plugin that declares its settings.

After an upgrade from 0.50.0 or earlier, what the last poll used counts until both
services have started. If you have no poller, as when cron runs `patchbay poll`, it counts for
good, because patchbay can't tell that no poller is coming. If you removed one of those
sources, select **Go on without**.

A service that has never started has noted nothing, and a variable that you add counts only
once its service has started with it. If the web service moves the sources before that, at its
own start or when you add a source, a source that only the poller's environment has isn't
moved, and patchbay doesn't poll it. The poller's log then names the variables that no longer
do anything: add that source on **Settings**. To avoid this, give both services the same
environment. If both have a source, but with different values, the service that moves the
sources uses its own. A settings file that lists sources at the first start replaces them all.

**A plugin that declares its settings** is set up on **Settings** too, under the same rules.
Its settings are always in the database. So while sign-in and the override are off, **Settings**
shows them read-only, and you set the plugin up with
[`patchbay settings import`](#plugins-in-the-settings-file). The other sources stay in the
env file. A plugin that needs no settings is polled as soon as it's installed:
**Settings > Sources** lists it, but there is nothing to edit.

If you remove a plugin, or it no longer loads, its settings stay, marked as not in use. Its
credential stays encrypted, and nothing connects with it. Select **Delete** to remove both. If a
later version of a plugin needs a setting that you haven't filled in, its polls fail, and
**Settings** names the setting.

When a new version turns a text setting into a secret, patchbay encrypts it at the next start.
Backups and exports from before then still have it as text, so consider changing it at the
source. If [the key file](#the-key-file) is lost, patchbay can't encrypt it, so the text can
show again after you remove the plugin.

### The key file

patchbay encrypts saved credentials and [webhook
URLs](deployment.md#notifications) in the database with a key in its own file:
`patchbay.key` beside the database, or the path in `PATCHBAY_KEY_FILE`. The first start
creates it, readable only by the user patchbay runs as. If you already have another file
with that name, such as the private key for HTTPS, patchbay leaves it alone and asks you to
set `PATCHBAY_KEY_FILE`. A copy of the database alone, such
as a backup, then doesn't give away your credentials. Someone who can read both files can
decrypt them.

`patchbay backup` doesn't copy the key file. Keep a copy of it yourself, [apart from the
database backups](deployment.md#back-up-the-key-file).

If the key file is missing, damaged, or the wrong one, **Settings** and the startup log
list the sources and webhooks that patchbay can't read. patchbay doesn't connect to those,
their polls fail, and it keeps the data it already has. Everything else works. Do one of
these:

- **If you have a copy of the key file,** put it back. The next poll uses it.
- **If the key is gone,** enter each credential on **Settings** and each URL on
  **Alerts > Transports** again. If the file is missing, patchbay creates a new one when
  you save the first of those. If it's damaged or unreadable, move it away first: patchbay
  never replaces an existing file.

While the file is missing and something in the database needs it, patchbay doesn't create a
new key for anything else: not for a new source, and not for an import, unless you add
`--new-key` to `patchbay settings import`.

If your data sources are also still [in the env file](#data-sources), entering a credential
again isn't enough, because the sources would move with the new key. If the old key is gone
for good, export your settings and import them again with a new key:

```sh
patchbay settings export /tmp/now.toml
patchbay settings import --new-key /tmp/now.toml
```

This makes a new key file and changes no setting. The import also moves the
sources to the database, unless something else keeps them in the env file. Enter again what patchbay can't
read, such as an SNMP credential with **Change secret**. `--new-key` never replaces a key file
that exists, not even a damaged one.

### Least privilege per source

patchbay never changes a network device. Give each source the narrowest
account that can do what the table says. Never reuse an admin account or token.

| Source | Least-privilege account |
|---|---|
| LibreNMS | One API token, generated by the admin account, or by another user allowed to edit devices. It covers every read, the **/ops** rediscovery request, and, while **Pin LibreNMS devices to their DNS addresses** is `once` (the default) or `follow`, the IP overrides that the poll, a **Sync** on **Ops**, and `patchbay pin-ips --apply` write: see [Keep monitoring through a DNS outage](deployment.md#keep-monitoring-through-a-dns-outage). These writes go to LibreNMS only, never to a network device. A token from a user that may only read, such as one with the **Global Read** role, works with the mode set to `off`; with pinning on, patchbay tries a write once a day until the token may edit devices |
| Oxidized | No account: its REST API has no authentication, so reach it only over a network you trust. If a proxy in front of it asks for a user name and password, enter them on **Settings**, or write them in the variable as `http://user:password@host:8888` |
| phpIPAM | An API app with **App permissions** set to **Read** and **App security** set to **SSL with App code token** |
| UniFi Network app | A local admin with **View Only** access to the Network application, without two-step sign-in: see [UniFi controllers](#unifi-controllers) |
| OPNsense | A dedicated user with only the privileges in [OPNsense privileges](#opnsense-api-user-privileges), including **System: Deny config write** |
| pfSense | A REST API key for a user with only the read access that [pfSense REST API package](#pfsense-rest-api-package) lists |
| vSphere | A vCenter user with the **Read-only** role, assigned on the vCenter root object with **Propagate to children** selected. The role holds `System.Anonymous`, `System.View`, and `System.Read`; the uplink CDP/LLDP hints (`QueryNetworkHint`) need only `System.Read` |

### UniFi controllers

The UniFi source reads the Network application. patchbay finds out which kind of
controller answers, so you only enter its address:

| Controller | Address | Tested on a real one |
|---|---|---|
| The Network application on your own server | `https://unifi.example.net:8443` | Yes |
| A UniFi OS console or gateway, such as a Dream Machine, a Cloud Gateway, or a Cloud Key Gen2 | `https://192.0.2.1`, with no path | **Not yet** |
| UniFi OS Server, on your own server | `https://unifi.example.net:11443` | **Not yet** |

**UniFi OS support, and UniFi gateways on either kind of controller, haven't been tested
on real hardware yet.** They are built from what other projects read, and tested against a
fake controller. If you try one, say in
[#686](https://github.com/dsmorgan/patchbay/issues/686) what works and what doesn't.

From one source, patchbay gets your UniFi switches, access points, and gateways, with their
ports, status, rates, and cables, and the wired and wireless clients. A gateway shows as
a firewall, and patchbay draws no cable on its internet ports. A USG gives rates only for its
internet ports. **You don't need an SNMP
credential or a config backup login for UniFi devices.**

**Make an account for patchbay:**

1. On the console, or in the self-hosted application, add an admin.
2. Restrict it to local access. A ui.com account doesn't work.
3. Give it **View Only** access to the Network application, and to nothing else.
4. Leave two-step sign-in off for it. patchbay can't enter a code.

patchbay doesn't support API keys for UniFi.

**Site:** patchbay reads the site `default`, or the only site that the account can see if there's
no `default`. If your controller has more than one,
enter the ID of the site to read in **Site**, under **Settings > Data sources**. The ID
isn't the site's name. It's in the address of the application's pages, after `/network/` or
`/site/`. patchbay reads one site, and if you change it, the devices of the old one leave
patchbay with the next poll. There's no variable for the env file. In the settings file, it's `site`.

**Certificate:** a console has a certificate that it signed itself, which patchbay doesn't
trust. Under **Certificate check**, give patchbay a CA file that covers it, or turn the check off for
this source.

**Test connection** says what's wrong:

| It says | What to do |
|---|---|
| The account needs a two-step code | Use a local account without two-step sign-in |
| The console refused the credential | Check the password, and that the account is a local one |
| Too many sign-ins (HTTP 429) | Wait a few minutes. The console counts failed sign-ins, so check the password before you try again |
| The account can't read the Network application | Give it **View Only** access to Network |
| The account can't see a site with that ID | Check **Site** |

patchbay signs in once for each poll, and otherwise only reads.

### LibreNMS discard rates

To collect per-port discard rates from LibreNMS, turn on **Collect discard rates
from LibreNMS** on **Settings**. It's off by default.

LibreNMS keeps discard rates in its per-port statistics, which its ports
listing can't return, so each port costs one extra API call
(`GET /api/v0/ports/{id}?with=statistics`) per poll. With the setting on,
patchbay makes that call only for ports on a stated cable (LLDP, UniFi, or
declared) whose far end is a switch, AP, firewall, or hypervisor, and skips
it when LibreNMS hasn't polled the port again since the last sample. The
samples land in `rate_history` beside the error rates; no page or alert
reads them
([#86](https://github.com/dsmorgan/patchbay/issues/86)). UniFi discard
rates need no setting: they arrive in the payload the collector already
reads.

`/ops` shows each source's poll time and, for LibreNMS, the number of
statistics calls the last poll made and the median poll time with discards
on and with them off, kept separately, so you can compare the cost of the
setting directly.

### Statistics backend

The **Statistics** section on **Settings** chooses where device graphs and
optional port rates come from. **LibreNMS** is the default and keeps the
current behavior. Choose **Grafana** to query a Prometheus-compatible
datasource (for example VictoriaMetrics) through Grafana.

- Add a **Grafana** data source with its address and a read-only service-account
  token, then set **Grafana datasource UID** to the datasource's UID (such as
  `mimir`).
- Graphs are rendered by Grafana's `/render/d-solo/<uid>/...` image endpoint
  (served by the standalone `grafana-image-renderer` service that Grafana
  reaches through `[rendering] server_url`). The dashboard named by **Grafana
  dashboard UID** (default `patchbay`) needs four timeseries panels, each with
  a textbox variable `expr` as its target expression and `title` as its title
  (`{{series}}` as the legend): `panelId=1` for bits/s (`Bps`, port traffic),
  `panelId=2` for packets/s (`pps`, unicast packets, errors, and discards),
  `panelId=3` for percent (CPU, memory, storage), and `panelId=4` for Celsius
  (temperature). The dashboard is provided as a reference template in
  [grafana-dashboard.json](grafana-dashboard.json) (Grafana's v2 dashboard
  schema, UID `patchbay`); it is meant to be provisioned or recreated in
  Grafana, not imported as a classic dashboard yet. Patchbay passes the full PromQL in `var-expr` and the
  device/interface name in `var-title`; TX/Out traffic is negated in the query
  so it draws below the axis. If the backend is unreachable or has no data for
  a device/interface, the graph or section is omitted; snapshots embed rendered
  images as data URIs.
- **Poll port rates from the statistics backend** is off by default. When on,
  the poll writes per-port bit rates, errors, and discards from the `snmp` job
  into `rate_history` and the ports' current rates (only interfaces already in
  patchbay; container/virtual interfaces are ignored). Existing collectors keep
  writing their rates either way. The poll shows as source `grafana` on `/ops`.
- The backend is extensible: adapters register in `src/patchbay/stats/` and
  can declare their own settings, data source, connection test, graphs, and
  optional rate polling, so a direct Prometheus/VictoriaMetrics adapter can be
  added without core changes.

### Certificate checks

By default, each source uses the check that `PATCHBAY_TLS_VERIFY` sets. To give a source
its own, change **Certificate check** when you edit it. For a server whose certificate comes
from your own CA, choose **on, with a CA file**, and enter the path of a PEM file where
patchbay runs. In a container, put the file in `./data` and enter `/data/<name>`. Both
services read it. It must be a regular file of at most 5 MB.

A stock vCenter serves a self-signed VMCA certificate that nothing trusts. Turn the check
off only until you fix that, and prefer either of the real fixes: install a certificate from
a CA you trust, or use the VMCA root certificate (`https://<vcenter>/certs/download.zip`) as
the CA file. With the check off, anything on the path can impersonate the server and receive
the credential.

### OPNsense API user privileges

Create a dedicated user for patchbay (System → Access → Users → +) with a
scrambled password and an API key. The API key authenticates all collector
calls; the password is never used. Grant the user only the privileges in
this table. A 403 on any endpoint is logged and skipped rather than failing
the whole poll, so partial grants degrade gracefully, and the poll's note
names the privilege to grant:

<!-- generated from PRIVILEGES in src/patchbay/collectors/opnsense.py; a test checks that they match -->
| Privilege | Need | What patchbay reads |
|---|---|---|
| Status: Interfaces | Required | Interfaces and VLAN sub-interfaces |
| System: Gateways | Required | Gateway health and status |
| Diagnostics: ARP Table | Required | ARP table → endpoint MAC/IP mapping |
| Diagnostics: NDP Table | Optional | NDP table → each host's IPv6 addresses, listed on the pages |
| Diagnostics: Routing tables | Required | Route table → subnet reachability |
| Services: ISC DHCPv4: Leases | Optional | ISC DHCPv4 lease table → hostname/IP mapping |
| Services: Dnsmasq DNS/DHCP: Settings | Optional | Dnsmasq lease table → hostname/IP mapping (also allows changes) |
| VPN: WireGuard: Status | Optional | WireGuard peers → tunnel objects with handshake-based health |
| Status: OpenVPN | Optional | OpenVPN sessions → tunnel objects |
| Status: IPsec | Optional | IPsec phase-1 SAs → tunnel objects |
| Diagnostics: Configuration History | Optional | Firewall config history on /configs |
| System: Deny config write | Recommended | Nothing: refuses config changes made with this key |

The names are copied exactly from OPNsense's own ACL definitions (core 26.1
and 26.7, Dnsmasq included, and the ISC DHCP plugin). Upstream has renamed ACL pages across
major releases, so if a 403 persists after a grant, search the privilege
list for the page the logged endpoint path suggests.

- The **Required** rows build the firewall's part of the model: its
  interfaces, gateways, routes, and the hosts it sees.
- Without the NDP row, the address lists on **All AP clients**, **All
  guests**, the Overview, and the device pages leave out the IPv6 addresses
  that only the firewall sees; the poll notes the 403, and nothing else
  changes.
- Without the VPN rows, tunnels stay off the maps and nothing else
  degrades. For DHCP leases, patchbay asks every enabled backend and combines
  the answers: ISC DHCPv4 and Dnsmasq are both on by default, so ISC static
  mappings do not hide Dnsmasq leases. Dnsmasq IPv6 leases are kept in the
  address lists without replacing an endpoint's IPv4 address, and are not
  added to address sightings because the MAC comes from the client's DUID,
  which can belong to another network card of the same host. Turn off a
  backend the firewall does not run under **Data sources**
  (`opnsense_isc_leases` and `opnsense_dnsmasq_leases` in `settings.toml`)
  so patchbay does not call its endpoint or note its missing privilege.
  **Services: Dnsmasq DNS/DHCP: Settings** also allows changing Dnsmasq's
  settings; add **System: Deny config write** to make OPNsense refuse
  config changes made with this key. Without the config-history row, the
  firewall stays off **/configs**.
- **System: Deny config write** unlocks nothing. It makes OPNsense refuse
  config changes made with this user's key, such as saving gateway settings
  or reverting a config backup, while patchbay's reads keep working. Grant
  it: **System: Gateways** also lets the key edit gateway settings,
  **Services: Dnsmasq DNS/DHCP: Settings** also lets it change Dnsmasq's
  settings, and **Diagnostics: Configuration History** also lets it revert and
  delete backups.

  The flag blocks only config saves. These privileges also unlock actions
  that change nothing in the config, and the flag doesn't stop them:
  **Status: Interfaces** can reload an interface, which can drop the WAN;
  **Status: OpenVPN** can kill sessions and start, stop, or restart
  OpenVPN; **Status: IPsec** can connect and disconnect tunnels;
  **Services: Dnsmasq DNS/DHCP: Settings** can stop or restart Dnsmasq;
  and **VPN: WireGuard: Status** and **System: Gateways** can reapply
  their service's settings. OPNsense has no narrower privilege for these
  reads, so guard the key as you would an admin password.

Don't grant these privileges, and remove any of them that you granted.

- **System: Firmware**. It's the only privilege that unlocks the firmware
  version read, but it can install and upgrade packages, and OPNsense 26.7
  marks it unrestricted. Without it, patchbay doesn't read the version and
  logs nothing: the firewall shows no OS version, and a version read
  earlier is cleared.
- **All pages**, which unlocks everything.
- **System: Configuration: Backups**, which OPNsense 26.1 names
  **Diagnostics: Backup / Restore**. It can restore a whole config, and it
  covers only the legacy backup page, not the API that config history
  reads.
- **Interfaces: Assign network ports**. It can reassign the firewall's
  ports, and it doesn't unlock the interfaces overview that patchbay reads.

The address can be a bare hostname (`fw1.example.net`, defaults to
HTTPS) or a full URL with a scheme (`http://fw1.example.net`) for
installations that do not terminate TLS on the management interface. Over
plain HTTP the API key and secret travel in cleartext on every poll, so
use it only on a management network you trust end to end.

### pfSense REST API package

pfSense CE has no REST API of its own that patchbay can read. This collector requires
the **pfSense REST API** package, [pfrest](https://github.com/pfrest/pfSense-pkg-RESTAPI)
(distinct from the older `pfsense-api` package). Install the package build
that matches your pfSense version, as the
[pfrest install docs](https://pfrest.org/INSTALL_AND_CONFIG/) say. The package is in
maintenance mode, and it will stop working once pfSense drops PHP: see
[its announcement](https://github.com/pfrest/pfSense-pkg-RESTAPI/discussions/962).

Then, in pfSense:

1. In **System > User Manager**, add a user for patchbay, and give it the privileges in
   the table below. To make the key, the user also needs the privilege for the
   **System > REST API > Keys** page, which you can remove afterwards.
2. In **System > REST API > Settings**, under **Authentication Methods**, select **Key**.
   It's off by default, and without it pfSense refuses every key.
3. On the same page, select **Read Only**, unless something else changes pfSense through
   this API. The API then answers reads only, whatever a key may do. Save.
4. Sign in to pfSense as the new user, and add a key in **System > REST API > Keys**. A key
   has the privileges of the user who makes it. pfSense shows the key only once.
5. In patchbay, enter the firewall's address and the key on **Settings**, under
   **Data sources**.

| Privilege | Need | What patchbay reads |
|---|---|---|
| REST API - /api/v2/interfaces GET | Required | Interfaces and VLAN sub-interfaces |
| REST API - /api/v2/status/interfaces GET | Required | Their status and addresses, and from those the networks on the **Routed** map. **Test connection** reads it too |
| REST API - /api/v2/status/gateways GET | Required | Gateway health, VPN gateways included, and how each WireGuard tunnel is |
| REST API - /api/v2/services/dhcp_servers GET | Required | DHCP static mappings |
| REST API - /api/v2/status/dhcp_server/leases GET | Optional | Active DHCP leases → hostname/IP mapping |
| REST API - /api/v2/diagnostics/arp_table GET | Optional | ARP table → endpoint MAC/IP mapping |
| REST API - /api/v2/routing/gateway/default GET | Optional | Which gateway is the default, if several interfaces have one: the maps draw the internet there |
| REST API - /api/v2/system/hostname GET | Optional | The firewall's name |
| REST API - /api/v2/system/version GET | Optional | The pfSense version |
| REST API - /api/v2/status/openvpn/servers GET | Optional | OpenVPN tunnels, with the next one |
| REST API - /api/v2/status/openvpn/clients GET | Optional | OpenVPN tunnels: patchbay needs both |
| REST API - /api/v2/status/ipsec/sas GET | Optional | IPsec tunnels |

If the key can't read something, or an older package doesn't have it, the poll says so,
and goes on with the rest. What patchbay read before stays until it ages out.
**WebCfg - All pages** also covers all of this, but it gives the key every right there is.

The address can be a URL (`https://firewall.example.internal`) or a bare hostname or IP
address, which defaults to HTTPS. A new pfSense has a self-signed certificate, so
patchbay refuses it until you choose a file with that certificate, or `off`, under
**Certificate check** on the source's form. Over `http://`, the API key travels in cleartext on every
poll, so use it only on a management network that you trust end to end.
(In the env file the key is `PFSENSE_API_KEY`; `PFSENSE_API_SECRET`, from this
collector's first round, is still read as a fallback.)

**The name.** With a hostname as its address, the firewall has that name. With an IP
address, a firewall that is new to patchbay gets its pfSense hostname and keeps it, also if
you change the hostname later. So set the hostname in pfSense first: it's `pfSense` by
default. A firewall that patchbay already shows by its address keeps the address as its
name, because its history, alerts, and settings are kept by name.

**WireGuard tunnels** come from their gateways in **System > Routing**: pfSense's own status
of a tunnel says only that its interface is on. If monitoring is off for that gateway, or
nobody set an address at the far end as its **Monitor IP**, pfSense can't tell whether the
tunnel is up. patchbay then shows the tunnel and its gateway as "not monitored", and neither
raises an alert for that. To have both watched, turn monitoring on, and set the **Monitor IP**
to an address at the far end. If the gateway then goes down, it raises a gateway alert, and
a second one if you declared the tunnel as expected.

**OpenVPN:** the REST API leaves out a peer-to-peer server with a shared key, or with a
tunnel network of /30 or smaller, so patchbay can't show that tunnel. For a firewall that
is the client of such a server, it can.

pfSense gives patchbay only IPv4 addresses of clients: the REST API has no NDP (IPv6
neighbor) table. patchbay doesn't read its routing table, NAT, or firewall rules. It knows
only the default routes, from the default gateway setting.

## Operator declarations

Facts no protocol can discover. All are optional. Add them on **Settings**, or
import them from [a settings file](#the-settings-file).

| On **Settings** | Meaning |
|---|---|
| Cables | A cable from a port to another device's port. If you don't know the port at the far end, leave it empty. If you delete the entry, the cable leaves the maps with the next poll |
| Same device, different name | Maps a chassis serial or a full DNS name that some source uses onto the device's own name. The routed view fuses hostnames through these too: if an IPAM or ARP name such as `nas1-st` is another name for `nas1`, it becomes another leg of nas1 instead of a host of its own. A name you enter with its domain, such as `nas1-st.example.net`, also covers `nas1-st`, unless that can be another host's name. It doesn't merge two devices that your sources both report |
| Unmanaged switches | Ports you know lead to an unmanaged switch, which patchbay shows even when too few MACs are live to infer one. A device that patchbay sees on the port is behind the switch, even if it's the only one. A name labels the switch |
| Management controllers | A BMC, CIMC, or iDRAC, and the server it manages |
| Internet connections | Your providers, and the port where each line arrives. See [More than one internet connection](#more-than-one-internet-connection) |
| Lines slower than their port | The real speed of the service on a port. patchbay measures load against it, and the map shows both: "10G (3G)" |
| Trunks that carry only some VLANs | The VLANs a trunk carries: numbers from 1 to 4094, and ranges such as `10-20`. patchbay reads a port's VLANs from the backed-up configs of FastIron and Netgear switches and from the firewall. For a trunk on a switch with no config it can read (Config backup is off for it, or patchbay can't read that model's VLANs), it assumes the trunk carries every VLAN, so add a row for it. A row also corrects what patchbay read: a row wins over the config. Each row says whether it is the same as the config (you can delete it), or differs from it |
| Patch panels | What a panel position looks like in your switches' port descriptions. Write the text with `#` where the number goes: `[#]` finds 12 in "nas1 lan1 [12]". For what that can't say, use a regular expression whose first group is the number, as the settings file does. Give each panel its own text to keep them apart. With no number of positions, the panel ends at the highest one in use. patchbay lists empty positions only up to 512; ports numbered past that still appear, without gap rows |
| Order on the Routed map | Networks, by VLAN number or name, that come first on the **Routed** map, in this order. The rest keep the order patchbay works out |

In **Cables**, **Unmanaged switches**, and **Trunks that carry only some VLANs**, a
device's name resolves the way discovered names do: through the names in **Same
device, different name** and the merge aliases, then by its canonical name, so
`core1.example.internal` and `Core1` both reach `core1`. A name that matches no
device stays as written. Two trunk entries whose names resolve to one port pass the
VLANs of both. The other settings need the device's own name, and the page says so
when an entry uses another one.

patchbay checks your entries against the network on every poll. A port carries
one cable, so when a current report shows that a port leads somewhere other than
your cable says, patchbay draws only the reported one, and **Settings** tells
you that the entry is stale. An old report that patchbay keeps only
because the host is powered off gives way to your entry instead.

One kind of port no protocol can describe: a mirror (SPAN) destination gets
copies of other ports' traffic, so its MAC table describes the rest of the
network instead of what it's cabled to. patchbay finds these ports in the device
config, doesn't infer anything from their MAC tables, and labels them on the
map. Only a cable that you add says where such a port leads.

When you delete an entry from **Same device, different name**, the next poll removes
its alias, and the old name stops resolving to the device. If you removed an entry
with a release before 0.24.0 and the old name still resolves, add the entry again,
let one poll run, and then delete it.

A cable you add replaces only the half-known (`?`-ended) evidence of the same
cable, not a second cable between the same two devices. A cable without a far port
and an LLDP or UniFi report from that port to the same device are one cable: the
live report is drawn, and your entry returns when discovery goes quiet, with the far
port discovery reported. The cable keeps one link-down alert throughout.

### More than one internet connection

Add one entry to **Internet connections** for each line:

| You have | Add |
|---|---|
| One provider, two lines: one cloud node with two cables to it | The provider twice, with a different port each time |
| Two providers, one port each | Each provider, with its port |

patchbay can't draw a provider without a port when another provider has one, or when
it isn't the first. The page marks such an entry **not on the map**.

The order matters: patchbay matches the lines, in that order, to the gateways your
firewall reports, and a provider shows its first line's gateway. A provider with no
matching gateway shows "no gateway reported" rather than borrowing another one's
status.
