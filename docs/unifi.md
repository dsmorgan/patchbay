# UniFi

patchbay reads your UniFi switches, access points, gateways, and clients from the UniFi Network
application. The devices need no SNMP credential and no config backup login.

> **UniFi OS and UniFi gateways aren't tested on real hardware yet.** The self-hosted application is.
> If you try a console or a gateway, say in
> [#686](https://github.com/dsmorgan/patchbay/issues/686) what works and what doesn't.

## Connect it

1. On the console, or in the self-hosted application, add an admin for patchbay:
   - Restrict it to **local access**. A ui.com account doesn't work.
   - Give it **View Only** access to the Network application, and nothing else.
   - Leave two-step sign-in off, because patchbay can't enter a code.
1. In patchbay, go to **Settings** > **Sources**, select **Add a source**, and choose **UniFi**.
1. Enter the address, the user name, and the password:

   | Controller | Address |
   |---|---|
   | The Network application on your own server | `https://unifi.example.net:8443` |
   | A console or gateway, such as a Dream Machine, Cloud Gateway, or Cloud Key Gen2 | `https://192.0.2.1`, with no port or path |
   | UniFi OS Server, on your own server | `https://unifi.example.net:11443` |

1. Set the [certificate check](sources.md#certificate-checks). A console signs its own certificate,
   so patchbay refuses it until you choose a CA file or turn the check off.
1. Select **Test connection**, and then save.

patchbay doesn't support UniFi API keys.

## Choose a site

If your controller has only one site, leave **Site** empty. Otherwise, enter the ID of the site to
read. The ID isn't the site's name: it's in the address of the application's pages, after
`/network/` or `/site/`.

patchbay reads one site. If you change it, the devices of the old one leave patchbay with the next
poll.

## If the test fails

| What it says | What to do |
|---|---|
| The account needs a two-step code | Use a local account without two-step sign-in |
| The console refused the credential | Check the password, and that the account is a local one |
| Too many sign-ins (HTTP 429) | Check the password, wait a few minutes, and then try again |
| The account can't read the Network application | Give it **View Only** access to Network |
| The account can't see a site with that ID | Check **Site** |

## What to expect on the maps

A gateway shows as a firewall. patchbay draws no cable on its internet ports. A USG gives traffic
rates only for its internet ports.
