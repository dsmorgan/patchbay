# Set up SNMP and SSH on your devices

What to configure on each type of device, so that patchbay can
[monitor it](devices.md) and [back up its config](config-backup.md).

| Device | SNMP | Config backup | Model |
|---|---|---|---|
| [Ruckus or Brocade ICX](#ruckus-or-brocade-icx) | Tried on an ICX 6450 | From the manual | `ironware` |
| [Netgear M4300](#netgear-m4300) | Tried | Tried | `netgear` |
| [Cisco IOS and IOS XE](#cisco-ios-and-ios-xe) | From the manual | From the manual | `ios` or `iosxe` |
| [VyOS](#vyos) | SNMPv2c tried, with `network` in place of `client` | From the manual | `vyos` |
| [pfSense](pfsense.md#monitor-it-over-snmp) | From the manual | Tried | `pfsense` |
| [OPNsense](opnsense.md#monitor-it-over-snmp) | Tried | Comes with the API | None |
| [UniFi](unifi.md) | Not needed | Not needed | None |
| [Anything else](#other-devices) | See the maker's guide | See the maker's guide | |

**Tried** means on a real device. If steps **from the manual** work for you, or don't,
[say so in an issue](https://github.com/dsmorgan/patchbay/issues).

The manuals are for FastIron 08.0.80 and M4300 software 12.0.15. Other versions can differ.

## Before you start

- In the examples, `192.0.2.50` is the patchbay host, and `192.0.2.1` is the device. Replace them.
- Replace `AUTH_PASSWORD`, `PRIVACY_PASSWORD`, and `BACKUP_PASSWORD` with passwords of your own. Use
  a different one for each, with at least 8 letters and digits. Some devices don't take symbols.
- On a switch, start at the `#` prompt. If yours ends in `>`, run `enable` first.
- Allow UDP 161, TCP 22, and ping from the patchbay host to the device.
- **Keep your admin session open** while you change how people sign in, and check in a second window
  that you can still sign in as admin. A mistake can lock you out.

### Check a backup account

From the patchbay host, sign in as the new user, such as with `ssh patchbay-backup@192.0.2.1`, and run
the command that shows the config. It must show all of it.

On a switch, the prompt must end in `#` right after you sign in. Only if yours can't do that, use an
[enable password](config-backup.md#add-an-enable-password), set on the switch and on the login in
patchbay. On an ICX, the usual enable password gives the account full admin rights.

## Ruckus or Brocade ICX

### SNMP

```
configure terminal
snmp-server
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

1. If the switch signs you in through RADIUS or TACACS+, stop here. Add a read-only account on that
   server instead, because the steps below replace it with local accounts.
1. Run `show users`. You need an account of your own with privilege 0, and its password: the next
   steps make the switch ask everyone for a local account. If you have none, add one in
   `configure terminal`:

   ```
   username YOUR_NAME privilege 0 password YOUR_PASSWORD
   ```

1. If SSH is off, turn it on by making a key. If SSH works already, skip this, because a new key
   changes the switch's [host key](config-backup.md#ssh-host-keys).

   ```
   configure terminal
   crypto key generate rsa modulus 2048
   ```

1. Add a read-only account, which is privilege 5:

   ```
   configure terminal
   username patchbay-backup privilege 5 password BACKUP_PASSWORD
   aaa authentication login default local
   aaa authentication login privilege-mode
   write memory
   ```

   With `privilege-mode`, everyone who signs in starts at the `#` prompt, with the rights of their
   own account.
1. [Check the account](#check-a-backup-account) with `skip-page-display`, and then
   `show running-config`. If the switch refuses one of them, allow it for read-only accounts, for
   example:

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
1. Check that LLDP sends and receives on the ports between your switches. patchbay finds the cables
   with it.
1. Save the configuration.

In patchbay, choose the level `authPriv`, with `SHA-512` and `AES`.

### Config backup

Only a level 15 account can show the config, and it can also change it. Use a password that you use
nowhere else.

1. Check that SSH is on with `show ip ssh`. To turn it on, run `ip ssh server enable` at the `#`
   prompt, before `configure`.
1. Add the account. The switch asks for the password twice:

   ```
   configure
   username patchbay-backup level 15 password
   ```

1. Let level 15 accounts start at the `#` prompt over SSH. Without this, the backup can look fine and
   miss most of the config:

   ```
   aaa authorization exec sshexec local
   line ssh
   authorization exec sshexec
   exit
   exit
   ```

1. Run `write memory`, and answer `y`.
1. [Check the account](#check-a-backup-account) with `show running-config`. Leave **Enable password**
   empty in patchbay.

## Cisco IOS and IOS XE

### SNMP

```
configure terminal
access-list 10 permit host 192.0.2.50
snmp-server view patchbay-all iso included
snmp-server group patchbay v3 priv read patchbay-all access 10
snmp-server user patchbay patchbay v3 auth sha AUTH_PASSWORD priv aes 128 PRIVACY_PASSWORD
lldp run
end
write memory
```

If you already use access list 10, pick another number. In patchbay, choose the level `authPriv`,
with `SHA` and `AES`.

If patchbay doesn't learn which port each host is on, the switch may also need a group for its VLAN
contexts. LibreNMS's
[Cisco example](https://docs.librenms.org/Support/SNMP-Configuration-Examples/) has it.

### Config backup

An account below privilege 15 sees only part of the config, so this account can also change it. Use a
password that you use nowhere else.

1. Check that you can sign in over SSH. If not, set a host name and a domain name, and then run
   `crypto key generate rsa modulus 2048` in `configure terminal`.
1. Check that you have a local account of your own with privilege 15. The next step makes the switch
   ask everyone for a local account, instead of a password that all share. If you have none, add one
   in `configure terminal`:

   ```
   username YOUR_NAME privilege 15 secret YOUR_PASSWORD
   ```

1. Add the account:

   ```
   configure terminal
   username patchbay-backup privilege 15 secret BACKUP_PASSWORD
   line vty 0 4
   login local
   end
   write memory
   ```

   If the config has more lines, such as `line vty 5 15`, do the same for those. If it has
   `aaa new-model`, leave out the two lines from `line vty 0 4`: your AAA setup decides who can sign in,
   and has to let this account start at privilege 15.
1. [Check the account](#check-a-backup-account) with `show running-config`.

## VyOS

### SNMP

This is SNMPv2c. Its community crosses the network in plain text, so use it only on a network that you
trust:

```
configure
set service snmp community COMMUNITY authorization ro
set service snmp community COMMUNITY client 192.0.2.50
commit
save
exit
```

SNMPv3 is encrypted. The engine ID is a number that you make up, in hexadecimal. Give each router a
different one, and don't change it later:

```
configure
set service snmp v3 engineid 000000000000000000000001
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
exit
```

In patchbay, choose the level `authPriv`, with `SHA` and `AES`. SNMPv3 here has no list of allowed
hosts, so limit UDP 161 with a firewall rule.

### Config backup

This account is an administrator, so it can also change the router. Use a password that you use
nowhere else. Don't call it `backup`, a name that VyOS keeps for itself.

```
configure
set service ssh
set system login user patchbay-backup authentication plaintext-password BACKUP_PASSWORD
commit
save
exit
```

[Check the account](#check-a-backup-account) with `show configuration commands`. The prompt ends in
`$`, not `#`.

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
