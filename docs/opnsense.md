# OPNsense

patchbay reads your OPNsense firewall's interfaces, gateways, routes, ARP table, DHCP leases,
VPN tunnels, and config history through its API.

## Connect it

1. In OPNsense, go to **System** > **Access** > **Users**, and add a user for patchbay with a
   scrambled password. patchbay never uses the password.
1. Give the user the [privileges](#privileges) below, and nothing else.
1. Make an API key for the user. OPNsense gives you a key and a secret.
1. In patchbay, go to **Settings** > **Sources**, select **Add a source**, and choose
   **OPNsense**.
1. Enter the address, the key, and the secret.
1. Set the [certificate check](sources.md#certificate-checks), and select
   **Test connection**. Then save.

The address is a name, such as `fw1.example.net`, which means HTTPS, or a full URL. With
`http://`, the key and secret cross the network in plain text at every poll.

## Privileges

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

If a privilege is missing, patchbay reads the rest, and the poll's note on **Ops** names the
privilege. The names are those of OPNsense 26.1 and 26.7. If you grant one and the note stays,
a newer OPNsense may have renamed it: search its privilege list for a similar name.

Without an optional privilege, only its data is missing. For example, without the VPN ones, the
maps show no tunnels.

### Protect the key

OPNsense has no read-only version of some of these privileges:

- **Grant System: Deny config write.** Without it, the key can also change gateway and Dnsmasq
  settings, and revert or delete config backups.
- **It doesn't block actions.** The key can still reload an interface, which can drop your
  internet connection, disconnect VPN tunnels, and restart OpenVPN or Dnsmasq.

patchbay does none of that, but someone with the key could. Guard it as you would an admin
password.

### Don't grant these

| Privilege | Why not |
|---|---|
| All pages | It unlocks everything |
| System: Firmware | It can install packages. Without it, patchbay only doesn't show the OPNsense version |
| System: Configuration: Backups (in 26.1, Diagnostics: Backup / Restore) | It can restore a whole config, and patchbay doesn't need it |
| Interfaces: Assign network ports | It can reassign the firewall's ports, and patchbay doesn't need it |

## Monitor it over SNMP

SNMP is optional. It adds port traffic and the firewall's health. The config history comes through
the API, so the firewall needs no config backup login.

1. In OPNsense, go to **System** > **Firmware** > **Plugins**, and install `os-net-snmp`.
1. Go to **Services** > **Net-SNMP**, turn it on, and have it listen only on the address that
   patchbay reaches. Leave the community empty. If you enter one, it also turns on unencrypted SNMP.
1. If a firewall rule is needed, allow UDP 161 and ping from the patchbay host only.
1. On the **SNMPv3 Users** tab, add a user with a password and an encryption key, and turn the user
   on. Apply.
1. In patchbay, [add the credential and the device](devices.md). Choose the level `authPriv`, with
   `SHA` and `AES`.

## DHCP leases

patchbay asks both ISC DHCPv4 and Dnsmasq for leases, and combines the answers. If your firewall
doesn't run one of them, turn it off under **OPNsense DHCP leases** on the **Sources** tab. The
poll then stops noting its missing privilege.

## Config history

With **Diagnostics: Configuration History**, **Configs** shows how the firewall's config
changed. patchbay replaces passwords and keys before it stores a version. See
[Config history](config-backup.md#config-history) for how many versions it keeps.
