# Config backup

patchbay's config backup engine, Oxidized, signs in to your devices over SSH, saves each
config, and keeps every version. **Configs** shows the versions and what changed. This page
is about the engine that the stack file runs. For your own Oxidized, see
[Use your own LibreNMS and Oxidized](own-engines.md).

[UniFi devices](unifi.md) need no config backup login.

## Set up backups for a device

1. On the device, make an account that can show the whole config, and turn on SSH. Make it
   **read-only** if the device can do that. See the steps for
   [common devices](device-setup.md).
1. In patchbay, go to **Settings** > **Devices**, and select **Give it a login** on the
   device's row.
1. Pick a saved login, or **New login...** and enter its name, user name, and password.
1. Check the [model](#choose-the-model), and save.

The first backup usually comes within a few minutes. The device's row says
**backed up**, or [what went wrong](#when-a-backup-fails). Open the first version on **Configs**
and check that it's the whole config, because an account with too few rights can give only part
of it, with no error.

To give one login to several devices, go to the **Logins** tab, select **Add a login**, and
open **Give it to devices now**.

You need to be signed in to change logins.

## Change a password

Change it on the **Logins** tab. The new password goes to every device that uses the login,
and the form lists them. patchbay never shows a saved password again.

If a device says that it waits for a password, an
[imported settings file](settings-file.md) gave it the login or another address. Check the
address, and save the device's form to send the password there.

For a device on the internet, you select a box to confirm its address before patchbay
sends a password there.

Deleting a login deletes its password and stops backups of its devices. The backups so far
stay.

## Add an enable password

If a device shows its config only in privileged mode, enter an **Enable password** on the
login. The engine enters it with `enable` after it signs in.

Don't set one for Linux hosts with the `linuxgeneric` model unless root can sign in with
that password. Oxidized runs `su -` with it there, and the backup times out if root is
locked. Give those hosts a login of their own.

## Choose the model

The model tells Oxidized which commands to use. It names the software, not the hardware:

| Device | Model |
|---|---|
| Cisco with IOS | `ios` |
| Cisco with IOS XE | `iosxe` |
| Ruckus or Brocade ICX or FastIron | `ironware` |
| HP or Aruba ProCurve | `procurve` |
| Netgear | `netgear` |
| pfSense | `pfsense` |
| VyOS | `vyos` |

patchbay fills the model in when it can tell from the monitoring engine. Otherwise, find
your device in
[Oxidized's supported systems](https://github.com/ytti/oxidized/blob/master/docs/Supported-OS-Types.md),
and enter the name in its **oxidized model** column.

> **Check the first backup with `netgear` or `tplink`.** The login must sign in straight at
> a prompt that ends in `#`. If it doesn't, set an enable password on the switch and on the
> login. Otherwise the backup can look fine and hold only an error message.

If **Settings** marks a model as unknown, the engine doesn't have it, and doesn't back the
device up.

## SSH host keys

An SSH host key proves that a device is the one that you think it is. The engine records
each device's key the first time that it answers, and checks it before every sign-in.

**The engine trusts the first key as it comes.** If something else answers at that address
the first time, it gets your login. So add devices from a network that you trust. To be
sure, compare the fingerprint under **SSH host keys** on the **Logins** tab with the
device's own, such as from `show ip ssh`.

A device whose key the engine couldn't read gets no login and no backup. The engine asks
again every minute.

### If a key changed

When a device presents another key, the engine refuses it before it sends the login.

1. Find out why the key changed. A replaced device, a factory reset, or a new key is
   normal. If you don't know why, don't trust the key.
1. Compare the fingerprint that patchbay shows with the device's own.
1. If they match, select **Forget key**. The engine then records the key only if it has the
   fingerprint that you confirmed.

On a device without a warning, **Forget key** trusts whatever key comes next. Use it only
right after you replace the device or its key.

**If patchbay says that a key changed without a forget request,** the engine lost its
recorded keys, such as after a restore, and trusted a new one. The device at that address
may already have your login. Compare the fingerprint at once. If it isn't the device's own,
change the password on your devices.

## When a backup fails

**Configs**, **Ops**, and the device's row say why.

| What it says | What to check |
|---|---|
| The device refused the login | The user name and password, and that the device accepts a password over SSH. Some take only a key |
| The engine signed in, but the device gave it no command line | What the account may do on the device |
| The engine signed in, and then the device stopped answering | The enable password, then the model. Oxidized can't tell which is wrong |
| The engine didn't recognize the device's prompt | The model |
| The backup took too long, and the engine stopped it | The model. A device that takes more than five minutes also does this |
| The device refused the connection on port 22, or the engine couldn't reach it | That the device and its SSH are on, and the address |
| The device didn't answer in time | The same, and any firewall between them |
| Its SSH host key changed | [The new key](#if-a-key-changed) |
| The device closed the connection | Its limit on sessions, then the login |
| The backup is taking longer than usual | The model, or wait: the engine usually tries one device at a time |

For anything else, look in the engine's log:

```sh
docker compose logs config-backup
```

After you correct a login, a model, or an address, the engine tries that device again by
itself, usually within a few minutes. It retries a refused login only once an hour, so that
a switch is less likely to lock the account.

If you fixed the problem outside patchbay, such as a cable or a firewall rule, the next try can take an
hour. To try every device now, run `docker compose restart config-backup`.

Old SSH algorithms, such as `diffie-hellman-group1-sha1`, work without any setting.

## Pause backups

Turn off **Config backup** on the device's row. The device keeps its login and its history.

## Config history

Oxidized keeps every version, and **Configs** shows them. patchbay hides the
passwords and keys that it recognizes, and says how many lines it redacted. If only a
hidden value changed, a comparison shows no difference.

patchbay itself stores the configs of an [OPNsense firewall](opnsense.md) and of some
plugins. It keeps the newest 50 versions of each device. To change that, set
**Config versions to keep** on the **Backups** tab. `0` keeps all of them.

Anyone who can read the engine's files can read your passwords for these devices, so protect
the `configs` volume and the Docker host. To back up the config history, see
[Files](files.md).
