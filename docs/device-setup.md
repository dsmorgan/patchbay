# Set up SNMP and SSH on your devices

What to configure on each type of device, so that patchbay can
[monitor it](devices.md) and [back up its config](config-backup.md).

| Device | SNMP | Config backup | Model |
|---|---|---|---|
| [Ruckus or Brocade ICX](#ruckus-or-brocade-icx) | Tried on an ICX 6450 | From the manual | `ironware` |
| [Netgear M4300](#netgear-m4300) | Tried | Tried | `netgear` |
| [Cisco IOS and IOS XE](#cisco-ios-and-ios-xe) | From the manual | From the manual | `ios` or `iosxe` |
| [VyOS](#vyos) | SNMPv2c tried | From the manual | `vyos` |
| [pfSense](pfsense.md#monitor-it-over-snmp) | Tried | Tried | `pfsense` |
| [OPNsense](opnsense.md#monitor-it-over-snmp) | Tried | Comes with the API | None |
| [UniFi](unifi.md) | Not needed | Not needed | None |
| [Anything else](#other-devices) | See the maker's guide | See the maker's guide | |

**Tried** means on a real device. If steps **from the manual** work for you, or don't,
[say so in an issue](https://github.com/dsmorgan/patchbay/issues).

## Before you start

- In the examples, `192.0.2.50` is the patchbay host, and `192.0.2.1` is the device. Replace them.
- Replace `AUTH_PASSWORD`, `PRIVACY_PASSWORD`, and `BACKUP_PASSWORD` with passwords of your own. Use
  different ones, with at least 8 characters.
- Allow UDP 161, TCP 22, and ping from the patchbay host to the device, and from nowhere else that
  doesn't need them.
- **Keep your admin session open** while you change how people sign in, and check in a second window
  that you can still sign in as admin. A mistake can lock you out.

To check a backup account, sign in from the patchbay host with `ssh backup@192.0.2.1`, and run the
command that shows the config. It must show all of it. On a switch, the prompt must end in `#`
right after you sign in. If it can't, add an
[enable password](config-backup.md#add-an-enable-password) to the login in patchbay.

## Ruckus or Brocade ICX

### SNMP

```
configure terminal
snmp-server view patchbay-all 1 included
snmp-server group patchbay v3 priv read patchbay-all
snmp-server user patchbay patchbay v3 auth sha AUTH_PASSWORD priv aes PRIVACY_PASSWORD
lldp run
write memory
```

In patchbay, choose the level `authPriv`, with `SHA` and `AES`. `lldp run` lets patchbay find the
cables between your switches.

To take SNMP from the patchbay host only, add `snmp-client 192.0.2.50`. It applies to every SNMP
user and community on the switch.

### Config backup

Privilege 5 is read-only. First make sure that you have an admin account with privilege 0, because
the switch then asks everyone for a local account:

```
configure terminal
crypto key generate rsa modulus 2048
username backup privilege 5 password BACKUP_PASSWORD
aaa authentication login default local
aaa authentication login privilege-mode
write memory
```

`crypto key generate` turns SSH on. Skip it if SSH works already, because a new key changes the
switch's [host key](config-backup.md#ssh-host-keys). `privilege-mode` applies to everyone who signs
in: they start at the `#` prompt, with the rights of their own account.

Check the account with `show running-config`. If the switch refuses the command, allow it for
read-only accounts:

```
configure terminal
privilege exec level 5 show running-config
write memory
```

## Netgear M4300

### SNMP

1. In the switch's web page, go to **Security** > **Management Security** > **Local User**, and add
   the user `patchbay` with **Read Only** access. Keep this account: the SNMP user belongs to it.
1. Go to **System** > **SNMP** > **SNMP V3** > **User Configuration**, select the user, and set
   SHA512 authentication and AES128 encryption, each with its own password.
1. Save the configuration.

In patchbay, choose the level `authPriv`, with `SHA-512` and `AES`. With `SHA`, the switch doesn't
answer.

### Config backup

Only a level 15 account can show the config, and it can also change it. Use a password that you use
nowhere else.

```
configure
username backup level 15 password
aaa authorization exec sshexec local
line ssh
authorization exec sshexec
exit
exit
write memory
```

The switch asks for the password after the second line. The `authorization` lines let level 15
accounts start at the `#` prompt over SSH. Without them, the backup can look fine and miss most of
the config. SSH is on by default.

Leave **Enable password** empty in patchbay.

## Cisco IOS and IOS XE

### SNMP

```
configure terminal
access-list 10 permit host 192.0.2.50
snmp-server group patchbay v3 priv access 10
snmp-server user patchbay patchbay v3 auth sha AUTH_PASSWORD priv aes 128 PRIVACY_PASSWORD
lldp run
end
write memory
```

If you already use access list 10, pick another number. In patchbay, choose the level `authPriv`,
with `SHA` and `AES`.

### Config backup

An account below privilege 15 sees only part of the config, so this account can also change it. Use a
password that you use nowhere else.

```
configure terminal
username backup privilege 15 secret BACKUP_PASSWORD
line vty 0 4
login local
transport input ssh
end
write memory
```

- **You need SSH first.** If it's off, set a host name and a domain name, and then run
  `crypto key generate rsa modulus 2048`.
- **`transport input ssh` turns Telnet off** on those lines.
- **If the config has `aaa new-model`,** the switch refuses `login local`. Your AAA setup then has to
  let the account sign in and start at privilege 15.

## VyOS

### SNMP

SNMPv2c is what was tried. Its community crosses the network in plain text, so use it only on a
network that you trust:

```
configure
set service snmp community COMMUNITY authorization ro
set service snmp community COMMUNITY client 192.0.2.50
commit
save
```

SNMPv3 is encrypted. These commands are from the manual:

```
configure
set service snmp v3 view patchbay oid 1
set service snmp v3 group patchbay view patchbay
set service snmp v3 group patchbay mode ro
set service snmp v3 group patchbay seclevel priv
set service snmp v3 user patchbay group patchbay
set service snmp v3 user patchbay auth type sha
set service snmp v3 user patchbay auth plaintext-password AUTH_PASSWORD
set service snmp v3 user patchbay privacy type aes
set service snmp v3 user patchbay privacy plaintext-password PRIVACY_PASSWORD
commit
save
```

In patchbay, choose the level `authPriv`, with `SHA` and `AES`.

### Config backup

Every VyOS account is an administrator, so this one can also change the router. Use a password that
you use nowhere else.

```
configure
set service ssh
set system login user backup authentication plaintext-password BACKUP_PASSWORD
commit
save
```

Check the account with `show configuration commands`. The prompt ends in `$`, not `#`.

## Other devices

patchbay needs the following, whatever the device:

- **SNMP:** a read-only SNMPv3 user with authentication and encryption, or a read-only SNMPv2c
  community. Limit it to the patchbay host.
- **Cables:** LLDP turned on.
- **Config backup:** SSH that takes a password, and an account that can show the whole config as soon
  as it signs in. Look for your device in
  [Oxidized's supported systems](https://github.com/ytti/oxidized/blob/master/docs/Supported-OS-Types.md)
  for the model, and in its
  [notes](https://github.com/ytti/oxidized/tree/master/docs/Model-Notes) for what the model expects.
