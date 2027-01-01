# The settings file

You don't need a settings file. Use one to set up a new install, keep your settings in
version control, or change many entries at once. It's a [TOML](https://toml.io) file:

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

[[patch_panels]]
name = "Basement"
size = 12
pattern = '\[(\d+)\]'

[[internet]]
provider = "Example Fiber"
port = "core1:1/0/16"
```

A port is `device:interface`. Every entry can have a `note`. The file never holds a
credential: an import reads those from [environment variables](#import-credentials).

> **Import a settings file only if you trust it.** It decides where patchbay sends your
> credentials. Before you import someone else's file, check each address, each variable
> name, and each `verify_certificate = false` in it. Unlike the forms, an import doesn't ask
> before it sends a credential to an address on the internet.

## Export your settings

On **Settings**, open the **File** tab, and then **Export these settings as a settings
file**. Or run:

```sh
docker compose exec -T patchbay patchbay settings export > settings.toml
```

An export leaves out credentials, webhook URLs, and the env file. It also leaves out what
you set on **Alerts**, the devices marked **Don't pin**, the neighbors you dismissed, the
positions on the maps, and how long a sign-in lasts. To move patchbay to another host, see
[Move to a new host](backup.md#move-to-a-new-host) instead. The export does describe your
network. Notes survive an import and an export, but comments in the file don't.

## Import on the page

1. Put the file at `settings.toml` beside the database, which is `/data/settings.toml` in
   the container. To use another path, set `PATCHBAY_SETTINGS_FILE` in
   [patchbay's env file](stack.md#edit-patchbays-env-file), and run `docker compose restart patchbay poller`. Step 1
   of [Import from the command line](#import-from-the-command-line) has the command to put
   the file there.
1. Open the **File** tab. It shows how the file differs from the settings in use.
1. Select the entries to import, and then **Import selected**. Deletions start
   unselected.

The page never imports devices, SNMP credentials, or any secret, so it also can't change
the address of a source that has a credential. Use the command for those. Editing the file
changes nothing until you import it.

## Import from the command line

> **The import makes your settings match the whole file, so start from an
> [export](#export-your-settings).** It deletes every entry that the file doesn't have, and
> sets every other setting back to its default. A deleted source, plugin, login, or SNMP
> credential loses its saved password or token too.
>
> Only these lists stay as they are if the file doesn't mention them at all: `sources`,
> `plugins`, `logins`, `device_logins`, `devices`, and `snmp_credentials`. If the file lists
> one source, the import deletes your other sources. To empty a list, write, for example,
> `sources = []`.

1. Put your file in the data volume:

   ```sh
   docker compose run --rm --no-deps -T --entrypoint sh patchbay \
     -c 'umask 077; cat > /data/settings.toml' < settings.toml
   ```

1. See what would change:

   ```sh
   docker compose exec patchbay patchbay settings import --dry-run
   ```

1. Import it:

   ```sh
   docker compose exec patchbay patchbay settings import
   ```

If you expected changes and it says `the settings already match the file`, patchbay read
another file than the one you edited. To import a file at another path, add the path to the command.

If the file has a mistake, the command imports nothing and exits with an error, so you can
run it at the end of a deploy script.

A device that the import adds goes to the monitoring engine with the next poll. One that
it removes leaves patchbay's list, but stays in the engine.

## Import credentials

The command reads credentials from its environment or [patchbay's env file](stack.md#edit-patchbays-env-file). If a
variable isn't set, the saved credential stays.

- **Data sources** use fixed names, such as `LIBRENMS_TOKEN`: see
  [Environment variables](environment.md#data-sources). The file must list the source.
- **SNMP credentials, logins, and plugins** name the variable in their entry. You choose
  the name. It must end in `_PASSWORD`, `_SECRET`, or `_COMMUNITY`, and can't be one that
  patchbay reads for itself.

```toml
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
snmp = "core"

[[logins]]
name = "switches"
user = "backup"
password_env = "SWITCH_BACKUP_PASSWORD"
enable_env = "SWITCH_ENABLE_SECRET"

[[device_logins]]
device = "sw1.example.net"
login = "switches"
model = "ios"
```

For example, a job that rotates a token can run:

```sh
export LIBRENMS_TOKEN="$NEW_TOKEN"
docker compose exec -T -e LIBRENMS_TOKEN patchbay patchbay settings import
```

When a credential isn't imported:

- **The address or certificate check of a source changes:** set its credential's variables
  too, or the command imports nothing. The same goes for any setting of a plugin.
- **The address variable of a source, such as `LIBRENMS_URL`, names another server than the
  file:** the command doesn't use the credential. Remove the variable or correct it.
- **A login goes to a new device or address:** the device waits for the password until you
  set the variable, or save the device's form on **Settings**. If the login has an enable
  password, the device waits until you set both variables.
- **Devices use the SNMP credential already:** the command refuses a new secret. Use
  **Change secret** on the **SNMP** tab.
- **Sources are still in the env file:** the command skips the sources in the file. See
  [Move sources out of the env file](sources.md#move-sources-out-of-the-env-file).

Old source lines in the env file count too, even if you saved a newer credential on
**Settings**. Delete them unless you manage the credentials there.

### If the key file is lost

First see [Back up and restore](backup.md#if-the-key-file-is-missing-or-wrong). If the key file is gone for good and patchbay
refuses to save a credential without it, make a new one:

```sh
docker compose exec patchbay patchbay settings export --force /tmp/now.toml &&
  docker compose exec patchbay patchbay settings import --new-key /tmp/now.toml
```

This changes no setting. Then enter again every credential that the old key encrypted, and
the webhook URLs on **Alerts**. `--new-key` never replaces a key file that exists.

## Plugins

A plugin that has settings gets its own entry. An export, or the plugin's documentation,
has the names:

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

You can import a plugin's settings while sign-in is off.

## The first start

On its first start, patchbay fills its database from the settings file. For a setting that
the file doesn't have, it uses the [old variable](environment.md#read-only-on-the-first-start)
if there is one. **Settings** lists the values that it couldn't import.

If the file has a mistake, or `PATCHBAY_SETTINGS_FILE` names a missing file, patchbay
imports nothing and doesn't poll until you fix it. **Settings** and the log say what's
wrong.

## Every setting

### Lists

| Name | Fields | More |
|---|---|---|
| `[[sources]]` | `source`, `address`, `app_id` (phpIPAM), optional `site` (UniFi) and `verify_certificate` | [Data sources](sources.md) |
| `[[plugins]]` | `source`, optional `verify_certificate`, `settings`, and `secret_env` | [Plugins](#plugins) |
| `[[devices]]` | `name`, `address` (an IP address), optional `snmp` (without it, the device isn't monitored), `polling = "paused"`, and `was` (earlier names) | [Devices](devices.md) |
| `[[snmp_credentials]]` | `name`, `version`, optional `community_env`. For v3, the fields in the example above | [Devices](devices.md) |
| `[[device_roles]]` | `device`, `role` (`"switch"`, `"router"`, `"firewall"`, `"ap"`, or `"hypervisor"`) | [Devices](devices.md) |
| `[[device_traversal]]` | `device`, optional `pass_through = true` | [Cables](declarations.md#add-a-cable) |
| `[[logins]]` | `name`, `user`, optional `password_env` and `enable_env` | [Config backup](config-backup.md) |
| `[[device_logins]]` | `device`, `login`, `model`, optional `paused = true` | [Config backup](config-backup.md) |
| `[[cables]]` | `from`, `to`, optional `authoritative = true` | [Cables](declarations.md#add-a-cable) |
| `[[aliases]]` | `name`, `device`, optional `authoritative = true` | [Other names](declarations.md#give-a-device-another-name) |
| `[[unmanaged_switches]]` | `port`, optional `name` | [Unmanaged switches](declarations.md#add-an-unmanaged-switch) |
| `[[components]]` | `component`, `part_of` | [Management controllers](declarations.md#tie-a-management-controller-to-its-server) |
| `[[internet]]` | `provider`, optional `port` | [Internet connections](declarations.md#add-your-internet-connections) |
| `[[capacities]]` | `port`, `capacity`, such as `"3G"` or `"500M"` | [Slower lines](declarations.md#set-the-real-speed-of-a-line) |
| `[[vlan_filters]]` | `port`, `vlans`, such as `[1, 24, "30-39"]` | [Trunks](declarations.md#limit-the-vlans-of-a-trunk) |
| `[[patch_panels]]` | `name`, `size` (0 for automatic), `pattern` (a regular expression) | [Patch panels](declarations.md#set-up-patch-panels) |
| `[[routed_order]]` | `network` | [Order on Routed](declarations.md#order-the-routed-map) |

`source` is `"librenms"`, `"oxidized"`, `"phpipam"`, `"unifi"`, `"opnsense"`, `"pfsense"`, or
`"vsphere"`. `verify_certificate` is `true`, `false`, or the path of a CA file in quotes.

For SNMP, `version` is `"v2c"` or `"v3"`, and `level` is `"authPriv"`, `"authNoPriv"`, or
`"noAuthNoPriv"`. `auth_protocol` is `"MD5"`, `"SHA"`, `"SHA-224"`, `"SHA-256"`, `"SHA-384"`,
or `"SHA-512"`. `privacy_protocol` is `"DES"`, `"AES"`, `"AES-192"`, `"AES-256"`,
`"AES-192-C"`, or `"AES-256-C"`.

### Single values

| Name | Default | On **Settings** |
|---|---|---|
| `poll_interval` | `300` (seconds) | Time between polls |
| `librenms_discards` | `false` | Collect discard rates from LibreNMS |
| `librenms_pin_ips` | `"once"` (or `"follow"`, `"off"`) | Pin LibreNMS devices to their DNS addresses |
| `update_check` | `true` | Check for new releases |
| `opnsense_isc_leases` | `true` | Query ISC DHCPv4 leases |
| `opnsense_dnsmasq_leases` | `true` | Query Dnsmasq leases |
| `backup_schedule` | `true` | Back up the database every day |
| `backup_at` | `"03:00"` | Daily backup at |
| `backup_keep` | `7` (0 keeps all) | Scheduled backups to keep |
| `snapshot_at` | None | Daily snapshot at |
| `snapshot_keep` | `"30,12m,3y,first"`: see [Snapshots](snapshots.md) | Snapshots to keep |
| `snapshot_share` | `false` | Deliver snapshot copies to the share |
| `alert_snapshot` | `false` | Take a snapshot on a critical alert |
| `alert_snapshot_cooldown` | `60` (minutes) | Wait between alert snapshots |
| `alert_snapshot_keep` | `10` (0 keeps all) | Alert snapshots to keep |
| `config_keep` | `50` (0 keeps all) | Config versions to keep |
