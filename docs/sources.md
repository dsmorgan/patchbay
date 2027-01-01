# Data sources

A data source is a system that patchbay reads, such as your firewall, your UniFi
controller, or vCenter. None is required, and patchbay never changes a network device.

With the stack file, LibreNMS and Oxidized already run as patchbay's engines, so you don't
add them. To use your own, see [Use your own LibreNMS and Oxidized](own-engines.md).

## Add a source

1. In the other system, [make an account for patchbay](#accounts) that can only read.
1. In patchbay, go to **Settings** > **Sources**, and select **Add a source**.
1. Choose the **Type of source**. You can have one source of each type.
1. Enter the address and the credential.
1. If the server signs its own certificate, set the [certificate check](#certificate-checks).
1. Select **Test connection**. It saves nothing, and says what's wrong within about 15
   seconds.
1. Select **Save**. patchbay reads the source with the next poll.

**Last poll**, on the source's row, then says **ok** or **failed**. If it stays at **never polled**,
the poller isn't running: see [Troubleshoot](troubleshoot.md).

**ok** can still mean that the account couldn't read everything. The source's note on **Ops** says
what's missing.

If patchbay doesn't have the system that you use, look for a [plugin](plugins.md).

## Accounts

Give patchbay an account of its own, with only the access below. Don't use an admin
account or token.

| Source | Address | Account |
|---|---|---|
| LibreNMS | `https://librenms.example.net` | An API token of a user who may edit devices. See below |
| Oxidized | `http://oxidized.example.net:8888` | None. Its API has no sign-in, so reach it only over a network that you trust. If a proxy asks for a login, enter that |
| phpIPAM | `https://ipam.example.net/api` | An API app with **App permissions** set to **Read**, and **App security** set to **SSL with App code token** |
| UniFi | `https://unifi.example.net:8443` | A local, view-only account. See [UniFi](unifi.md) |
| Omada | `https://omada.example.net` | An Open API application with read permission. See [Omada](omada.md) |
| OPNsense | `firewall.example.net` | A user with the privileges in [OPNsense](opnsense.md) |
| pfSense | `firewall.example.net` | A key with the privileges in [pfSense](pfsense.md) |
| vSphere (vCenter, or an ESXi host) | `vcenter.example.net` | A user with the **Read-only** role on the vCenter root object, with **Propagate to children** selected |

**LibreNMS:** patchbay uses the token to read, to ask for a rediscovery from **Ops**, and to
pin each device to its address, which keeps monitoring working
[while DNS is down](dns-outage.md). A token of a user who can only read, such as one with
the **Global Read** role, also works if you turn off **Pin LibreNMS devices to their DNS
addresses** on the **Polling** tab.

## Certificate checks

patchbay checks the certificate of each `https` source. Under **Certificate check**, choose:

| Choice | When to use it |
|---|---|
| **use the default** | Follows `PATCHBAY_TLS_VERIFY`, which is on unless you [change it](environment.md) |
| **on** | The certificate comes from a public CA |
| **on, with a CA file** | The certificate comes from your own CA, or the server signed it itself |
| **off** | Only until you can use one of the others |

> **With the check off, patchbay can't tell who answers.** Something else on your network can
> pose as the server and get the credential.

The CA file is a PEM file of at most 5 MB, at a path where patchbay runs. In a container, put it
in the data volume (see [Files](files.md)), and enter `/data/<name>`.

A new vCenter has a certificate from its own CA. Download that CA's root certificate from
`https://<vcenter>/certs/download.zip`, and use it as the CA file.

## Change a source

Select **Edit**. patchbay never shows a saved credential again. Leave it empty to keep it.

Enter the credential again if you change the address, phpIPAM's app ID, any setting of a
plugin, or the certificate check. Otherwise, someone who can edit sources could send
the credential to a server of their own.

patchbay doesn't follow redirects. Enter the address that the source finally answers at, such
as `https://` instead of `http://`.

## Who can edit sources

| Sign-in | Data sources on **Settings** |
|---|---|
| On | Anyone who signs in can edit them |
| Off | Read-only |
| Off, with `PATCHBAY_OPEN_SOURCE_EDITING=on` in the env file | Anyone who can open patchbay can edit them |

Use `PATCHBAY_OPEN_SOURCE_EDITING` only if you trust everyone on the network, or if a proxy
handles sign-in. Also set `PATCHBAY_ALLOWED_HOSTS`: without it, a web page that you visit can edit
the sources through your browser. See [HTTPS and proxies](https.md#limit-the-names-that-patchbay-answers-to).

Both go in [patchbay's env file](stack.md#edit-patchbays-env-file). Then run `docker compose restart patchbay poller`. If
**Settings** still shows the sources as read-only, the variable is in the wrong file.

Devices, SNMP credentials, and config backup logins always need sign-in.

## Move sources out of the env file

A new install from the stack file keeps its sources in the database from the start. Skip this
section unless you set sources with [variables](environment.md#data-sources).

The sources stay in the env file until you first turn on sign-in or
`PATCHBAY_OPEN_SOURCE_EDITING`. patchbay then moves them to its database, once and for good, and
polling goes on. Delete their lines from the env file afterward, so that the credentials don't
stay in a text file.

If **Settings** says that the sources are **still in your env file**, it also says why:

- **One service doesn't have a source's variables.** Give the web service and the poller the
  same variables. Then run `docker compose restart patchbay poller`, or `docker compose up -d` if you
  set them in a compose file.
- **A value can't be moved,** such as an address with a `?` in it. Correct the line.
- **You removed a source.** Run `docker compose restart patchbay poller`. If it's still named,
  select the button to go on without it.
- **The key file is missing.** See [Back up and restore](backup.md#if-the-key-file-is-missing-or-wrong).

**Give both services the same environment before you turn on sign-in.** A source that only the
poller has can be left behind. The poller's log then names its variables, and you add the source on
**Settings**.
