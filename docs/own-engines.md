# Use your own LibreNMS and Oxidized

If you already run LibreNMS or Oxidized, patchbay can read them instead of the engines in its
stack. It adds and deletes no devices there. By default, it does set an IP override on the
LibreNMS devices that have none, so that a [DNS outage](dns-outage.md) doesn't mark them all
down. You can turn that off.

## Install patchbay without the engines

[Install patchbay](install.md) with `compose.app.yaml`, and set the first password. Setup then
goes straight to its last screen, because you add your devices in your own LibreNMS.

## Connect LibreNMS and Oxidized

1. In LibreNMS, make an API token at `/api-access`. [Data sources](sources.md) says which
   account it needs.
1. On the last setup screen, or on **Settings > Sources**, add **LibreNMS** with its address
   and the token. Select **Test connection**, and then **Save**.
1. Add **Oxidized** the same way, with the address of its web API, such as
   `http://oxidized.example.net:8888`.
1. On **Ops > Collect**, select **Poll all sources**. Each source reports `[ok]`.

If a test fails:

- **`Connection refused`:** the address doesn't work from inside the container. `localhost` is
  the container itself. Use a name or address that other machines use to reach the engine.
- **`401` from LibreNMS:** the token is wrong.

Oxidized's web API has no sign-in, so anyone who can reach its port can read every config.
Limit who can reach it.

If LibreNMS doesn't recognize a device, patchbay lists it on **Overview** under **Other
monitored devices**, and raises no alert when it goes down. Select **choose** beside it, and pick
its role.

## Write Oxidized's files

If your Oxidized isn't set up yet, it needs a `config` and a device list. This is a minimal
`config`. Change the login, and the paths if yours differ:

```yaml
username: backup-user
password: backup-pass
model: junos                # the default, which router.db overrides per device
interval: 3600
rest: 0.0.0.0:8888          # patchbay reads the configs over this API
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

`router.db` has a `name:ip:model` line for each device:

```text
core-switch:192.0.2.2:powerconnect
edge-switch:192.0.2.3:ios
```

- Use read-only accounts on the devices.
- List real devices only. Oxidized exits with `source returns no usable nodes` if no line has
  a device that it can use.
- Back up the git repository. It's your config history, and nothing can make it again.

## Use your files in the stack's Oxidized

The Oxidized in the stack can use your `config` and `router.db`, in place of the logins on **Settings**.
Start the stack, and copy both in. Oxidized starts by itself once the list has a device:

```sh
for f in config router.db; do
  docker compose exec -T -u oxidized config-backup \
    sh -c "umask 027; cat > /home/oxidized/.config/oxidized/$f" < $f
done
```

If Oxidized runs already, restart it after a change: `docker compose restart config-backup`.

## Move to the engines in the stack

You can change to `compose.yaml` later, and let patchbay run both engines. Your graphs and
config history stay in your own LibreNMS and Oxidized: the new engines start without them.

1. [Back up](backup.md) patchbay.
1. On **Settings > Devices**, under **Adopt devices**, select the devices to take from your
   LibreNMS, and review the adoption. patchbay keeps them on its own list, and changes nothing
   in LibreNMS. If LibreNMS doesn't give out an SNMP secret, the review asks you for it.
   patchbay can't adopt a device that LibreNMS checks only by ping or over SNMP v1.
1. Give each device a [config backup login](config-backup.md). patchbay can't read them from
   your `router.db`.
1. If `compose.override.yaml` sets `user:` for patchbay, remove it, and give a `data` folder back to
   uid 10001, as [Fix a permission error](files.md#fix-a-permission-error) shows.
1. In your patchbay folder, replace the stack file, and start the engines. If your `.env` sets
   `PATCHBAY_VERSION`, set `PATCHBAY_ENGINES` to the same release first:

   ```sh
   curl -fsSLO https://github.com/dsmorgan/patchbay/releases/latest/download/compose.yaml
   docker compose up -d
   ```

1. On **Settings > Sources**, delete your LibreNMS and Oxidized. Until you do, patchbay uses
   them and not the engines in the stack.

The next poll adds the adopted devices to the monitoring engine.

## Switch from files that you wrote for the stack's Oxidized

patchbay never writes over a `config` or `router.db` that it didn't write. If you put your own
in the stack's Oxidized, they keep working, but the config backup switches on **Settings >
Devices** do nothing. To let patchbay write them:

1. On **Settings > Devices**, add an [SNMP credential](devices.md#add-an-snmp-credential) if you have none, and then each device
   with its login and model. For one login on many
   devices, add the devices first, and then add the login on **Settings > Logins** with
   **Give it to devices now**.
1. On **Settings > Logins**, select **Review the switch to patchbay's files**. It lists the
   devices that patchbay would back up, and changes nothing. A device that isn't on the list
   stops being backed up.
1. Select **Switch**.

The switch replaces your whole `config`, so other settings in it, such as groups or another
interval, don't carry over. Oxidized's web pages and API are off from then, and **Configs**
starts a new history if yours was in another folder.

patchbay keeps your files beside its own, as `config.hand-written-<time>` and
`router.db.hand-written-<time>`. They can hold passwords, so delete them when you no longer
need them.
