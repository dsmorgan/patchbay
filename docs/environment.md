# Environment variables

This page lists every variable that patchbay reads. A new install from the stack file
needs none of them: you set up the rest on [Settings](settings.md).

Put them in patchbay's env file, one `NAME=value` on each line. In the container, the file is
`/data/.env`: see [The stack file](stack.md#edit-patchbays-env-file) for how to edit it. Then run:

```sh
docker compose restart patchbay poller
```

You can also set a variable with `environment:` in `compose.override.yaml`, for both services.
It wins over the file. After you change it, run `docker compose up -d` instead, because
`restart` doesn't apply it.

The `.env` file beside `compose.yaml` is a different one. It has the image versions, the port,
the volumes, and `TZ`. Any other variable from this page has no effect there, and patchbay doesn't
warn you.

## Paths and basics

| Variable | Default | What it sets |
|---|---|---|
| `PATCHBAY_ENV` | `./.env`; `/data/.env` in the image | The path of the env file. Set it in the environment, not in the file |
| `PATCHBAY_DB` | `patchbay.db`; `/data/patchbay.db` in the image | The path of the database |
| `PATCHBAY_KEY_FILE` | `patchbay.key` beside the database | The [key file](backup.md), which encrypts saved credentials. Both services need the same one |
| `PATCHBAY_SETTINGS_FILE` | `settings.toml` beside the database | The path of [the settings file](settings-file.md) |
| `PATCHBAY_SNAPSHOT_DIR` | `snapshots/` beside the database | Where patchbay writes [snapshots](snapshots.md) |
| `PATCHBAY_SNAPSHOT_DELIVER_DIR` | None | A second folder for a copy of each snapshot. It wins over the share setting on **Settings** |
| `PATCHBAY_TLS_VERIFY` | `1` | The certificate check for sources and the OIDC provider: `1`, `0`, or the path of a CA file. With `0`, something else can pose as either. Each source can have its own |
| `PATCHBAY_BUILD` | Set by the image | The build shown in the page header |
| `PATCHBAY_STACK` | Set by the stack file | The stack file's revision. Don't set it yourself |
| `TZ` | `UTC` in the stack | The [time zone](settings.md#set-the-time-zone). Set it in the `.env` beside the stack file |

## Serving the pages

| Variable | Default | What it sets |
|---|---|---|
| `PATCHBAY_TLS` | `off` | `direct` makes patchbay serve [HTTPS](https.md) itself |
| `PATCHBAY_TLS_CERT` | None | The PEM certificate chain. Needed for `direct` |
| `PATCHBAY_TLS_KEY` | None | The PEM private key. Needed for `direct` |
| `PATCHBAY_ALLOWED_HOSTS` | Any | The host names that patchbay answers to, separated by commas, each with an optional port. Set it if sign-in is off: see [HTTPS](https.md#limit-the-names-that-patchbay-answers-to) |

## Sign-in

See [Sign-in and passwords](sign-in.md) for how to use these.

| Variable | Default | What it sets |
|---|---|---|
| `PATCHBAY_AUTH` | `password` if there is a password, else `none` | `none`, `password`, or `oidc` |
| `PATCHBAY_PASSWORD_HASH` | None | The password, as the output of `patchbay hash-password` |
| `PATCHBAY_PASSWORD` | None | The password in plain text. Use the hash instead |
| `PATCHBAY_SESSION_HOURS` | 30 days, or your choice on **Settings** | How long a sign-in lasts, from 1 to 8760 hours |
| `PATCHBAY_SESSION_SECRET` | Made on the first use | The secret that signs session cookies |
| `PATCHBAY_OPEN_SOURCE_EDITING` | `off` | `on` lets everyone edit the data sources while sign-in is off. See [Who can edit sources](sources.md#who-can-edit-sources) |

For `PATCHBAY_AUTH=oidc`:

| Variable | Default | What it sets |
|---|---|---|
| `PATCHBAY_OIDC_CLIENT_ID` | Required | The client ID |
| `PATCHBAY_OIDC_CLIENT_SECRET` | Required | The client secret |
| `PATCHBAY_OIDC_AUTH_URL` | Required | The provider's authorization endpoint |
| `PATCHBAY_OIDC_TOKEN_URL` | Required | The provider's token endpoint |
| `PATCHBAY_OIDC_USERINFO_URL` | None | Where to read who signed in. Without it, patchbay uses the ID token |
| `PATCHBAY_OIDC_SCOPES` | `openid email profile` | The scopes to ask for |
| `PATCHBAY_OIDC_IDENTITY_PATH` | `email` | The claim that identifies a person |
| `PATCHBAY_OIDC_ALLOWED` | Anyone at the provider | Who may sign in, separated by commas. Set it: without it, everyone with an account at the provider can sign in |
| `PATCHBAY_OIDC_REDIRECT_URL` | Taken from the request | The redirect URL that you registered |

## MCP

| Variable | Default | What it sets |
|---|---|---|
| `PATCHBAY_MCP_TOKEN` | None | The token for [the MCP endpoint](mcp.md). It wins over one that you made on **Settings** |
| `PATCHBAY_MCP_CONFIG_DIFFS` | `off` | `on` lets an assistant read config changes |

## Data sources

patchbay uses these only until its database takes over your sources, which happens when
sign-in is on. After that, only `patchbay settings import` reads them, for the
credentials. See [Data sources](sources.md#move-sources-out-of-the-env-file).

| Source | Variables |
|---|---|
| LibreNMS | `LIBRENMS_URL`, `LIBRENMS_TOKEN` |
| Oxidized | `OXIDIZED_URL`, such as `http://host:8888`. With a proxy that asks for a login: `http://user:password@host:8888` |
| phpIPAM | `IPAM_URL`, `IPAM_APP_ID`, `IPAM_TOKEN` |
| UniFi | `UNIFI_URL`, `UNIFI_USER`, `UNIFI_PASS` |
| Omada | `OMADA_URL`, `OMADA_CLIENT_ID`, `OMADA_CLIENT_SECRET` |
| OPNsense | `OPNSENSE_HOST`, `OPNSENSE_API_KEY`, `OPNSENSE_API_SECRET` |
| pfSense | `PFSENSE_HOST`, `PFSENSE_API_KEY` (or its older name, `PFSENSE_API_SECRET`) |
| vSphere | `VSPHERE_HOST`, `VSPHERE_USER`, `VSPHERE_PASS`, and optional `VSPHERE_TLS_VERIFY`, its own certificate check |

## Read only on the first start

patchbay reads these older variables once, when it makes its database. Later, they do
nothing, and **Settings** lists the ones that you can delete. Use **Settings** or
[the settings file](settings-file.md) instead.

| Variable | In the settings file |
|---|---|
| `PATCHBAY_POLL_INTERVAL` | `poll_interval` |
| `PATCHBAY_LIBRENMS_DISCARDS` | `librenms_discards` |
| `PATCHBAY_SNAPSHOT_AT` | `snapshot_at` |
| `PATCHBAY_SNAPSHOT_KEEP` | `snapshot_keep` |
| `PATCHBAY_ALERT_SNAPSHOT` | `alert_snapshot` |
| `PATCHBAY_ALERT_SNAPSHOT_COOLDOWN` | `alert_snapshot_cooldown` |
| `PATCHBAY_ALERT_SNAPSHOT_KEEP` | `alert_snapshot_keep` |
| `PATCHBAY_CONFIG_KEEP` | `config_keep` |
| `PATCHBAY_LINKS` | `[[cables]]` |
| `PATCHBAY_ALIASES` | `[[aliases]]` |
| `PATCHBAY_UNMANAGED` | `[[unmanaged_switches]]` |
| `PATCHBAY_RELATED` | `[[components]]` |
| `PATCHBAY_WAN_NAME`, `PATCHBAY_WAN_PORT` | `[[internet]]` |
| `PATCHBAY_CAPACITY` | `[[capacities]]` |
| `PATCHBAY_VLAN_FILTER` | `[[vlan_filters]]` |
| `PATCHBAY_PANELS` | `[[patch_panels]]` |
| `PATCHBAY_ROUTED_ORDER` | `[[routed_order]]` |

## Proxies and other libraries

patchbay passes the other variables in the env file to the libraries that it uses, such as
`HTTPS_PROXY`, `NO_PROXY`, `SSL_CERT_FILE`, and `REQUESTS_CA_BUNDLE`.

It skips the ones that change how programs run, and names them in the log: `PATH`, `HOME`,
and those for Python, the system's loader, OpenSSL, and the shell. If you need one, set it
with `environment:` in `compose.override.yaml` and run `docker compose up -d`, or use
`Environment=` in a Podman drop-in.
