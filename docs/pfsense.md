# pfSense

patchbay reads your pfSense firewall's interfaces, gateways, DHCP leases, ARP table, and VPN
tunnels. pfSense has no API of its own for this, so you first install a package.

> **The package is in maintenance mode.** It will stop working once pfSense drops PHP: see
> [its announcement](https://github.com/pfrest/pfSense-pkg-RESTAPI/discussions/962).

## Before you start

- Install the [pfSense REST API package](https://github.com/pfrest/pfSense-pkg-RESTAPI)
  (pfrest), in the build for your pfSense version. Its
  [install guide](https://pfrest.org/INSTALL_AND_CONFIG/) has the steps. The older
  `pfsense-api` package doesn't work.
- Set the firewall's hostname in pfSense. A new pfSense is called `pfSense`. If you connect by IP
  address, patchbay takes the hostname once and keeps it, also if you change it later.

## Connect it

1. In **System** > **User Manager**, add a user for patchbay with the [privileges](#privileges)
   below. Also give it the one for the **System > REST API > Keys** page, which you can remove
   after step 4.
1. In **System** > **REST API** > **Settings**, under **Authentication Methods**, select **Key**.
   Without it, pfSense refuses every key.
1. On the same page, select **Read Only**, unless something else changes pfSense through this API.
   Save.
1. Sign in to pfSense as the new user, and add a key in **System** > **REST API** > **Keys**. A
   key has the privileges of the user who makes it, and pfSense shows it only once.
1. In patchbay, go to **Settings** > **Sources**, select **Add a source**, choose **pfSense**, and
   enter the address and the key.
1. Set the [certificate check](sources.md#certificate-checks). A new pfSense signs its own
   certificate, so patchbay refuses it until you choose a CA file or turn the check off.
1. Select **Test connection**, and then save.

The address is a name or an IP address, which means HTTPS, or a full URL. With `http://`, the key
crosses the network in plain text at every poll.

## Privileges

| Privilege | Need | What patchbay reads |
|---|---|---|
| REST API - /api/v2/interfaces GET | Required | Interfaces and VLANs |
| REST API - /api/v2/status/interfaces GET | Required | Their status and addresses, for the **Routed** map. **Test connection** reads it too |
| REST API - /api/v2/status/gateways GET | Required | Gateways and WireGuard tunnels |
| REST API - /api/v2/services/dhcp_servers GET | Required | DHCP static mappings |
| REST API - /api/v2/status/dhcp_server/leases GET | Optional | DHCP leases |
| REST API - /api/v2/diagnostics/arp_table GET | Optional | The ARP table |
| REST API - /api/v2/routing/gateway/default GET | Optional | The default gateway, if several interfaces have one |
| REST API - /api/v2/system/hostname GET | Optional | The firewall's name |
| REST API - /api/v2/system/version GET | Optional | The pfSense version |
| REST API - /api/v2/status/openvpn/servers GET | Optional | OpenVPN tunnels, with the next one |
| REST API - /api/v2/status/openvpn/clients GET | Optional | OpenVPN tunnels. patchbay needs both |
| REST API - /api/v2/status/ipsec/sas GET | Optional | IPsec tunnels |

If the key can't read something, the poll's note on **Ops** names it, and patchbay reads the rest.
Don't grant **WebCfg - All pages**: it gives the key every right there is.

## Monitor it over SNMP

SNMP is optional. It adds port traffic and the firewall's health.

1. In pfSense, go to **Services** > **SNMP**, and turn on the service. You don't need the NET-SNMP
   package.
1. Replace the community `public` with one of your own, and bind the service to the interface that
   patchbay reaches. Save.
1. If patchbay reaches the firewall through its WAN interface, allow UDP 161 and ping from the
   patchbay host only.
1. In patchbay, [add the credential and the device](devices.md). It's SNMPv2c.

SNMPv2c sends the community in plain text, so use it only on a network that you trust.

## Back up its config

1. In **System** > **User Manager**, add a user, such as `backup`. Don't use `admin`: it gets a
   console menu instead of a command line.
1. Save, and then edit the user. Under **Effective Privileges**, add only **User - System: Shell
   account access**.
1. In **System** > **Advanced** > **Admin Access**, turn on **Secure Shell**, and set **SSHd Key
   Only** to **Password or Public Key**.
1. If patchbay reaches the firewall through its WAN interface, allow TCP 22 from the patchbay host
   only.
1. Check the account from the patchbay host. This prints `1`:

   ```sh
   ssh backup@192.0.2.1 'grep -c "<pfsense>" /cf/conf/config.xml'
   ```

1. In patchbay, [give the device the login](config-backup.md#set-up-backups-for-a-device), with the
   model `pfsense` and no enable password.

> **pfSense treats this account as an administrator.** It can read every secret in the config, such as
> VPN keys and password hashes, and may be able to change the firewall. pfSense has no read-only shell
> account, so use a password that you use nowhere else.

## Watch WireGuard tunnels

pfSense knows whether a WireGuard tunnel is up only from the tunnel's gateway. If patchbay shows a
tunnel as **not monitored**, it raises no alert for it. To correct that:

1. In pfSense, go to **System** > **Routing**, and edit the tunnel's gateway.
1. Turn on gateway monitoring.
1. Set the **Monitor IP** to an address at the far end.

## What patchbay can't read

- **Some OpenVPN servers:** the package leaves out a peer-to-peer server with a shared key, or with
  a tunnel network of /30 or smaller. patchbay can show such a tunnel if this firewall is the client.
- **IPv6 addresses of clients.**
- **The routing table, NAT, and firewall rules.** patchbay knows only the default routes.
