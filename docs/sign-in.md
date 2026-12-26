# Sign-in and passwords

patchbay has one password, and no user accounts or roles. You set the password when you
[install patchbay](install.md#set-the-first-password). Instead, patchbay can use the accounts of a
[sign-in provider](#sign-in-with-a-provider-oidc).

Run the commands where `compose.yaml` is.

## Change the password

1. Open **Settings > Sign-in**.
1. Under **Password**, enter the current password and the new one, and select **Change the
   password**.

Every other browser has to sign in again.

## Reset a lost password

On the host, run:

```sh
docker compose exec patchbay patchbay access set-password
```

With Podman, and with `sudo` first for a rootful install:

```sh
podman exec -it patchbay patchbay access set-password
```

The command asks for the new password twice, and signs everyone out. You don't need to restart
anything, and you lose no data.

**If the command refuses and names a variable,** your configuration sets the password. The variable is
in `compose.override.yaml` or in [patchbay's env file](stack.md#edit-patchbays-env-file). With
`PATCHBAY_AUTH=oidc`, reset the password at your provider. With `PATCHBAY_AUTH=none`, sign-in is off, and a
new password alone doesn't turn it on: see [Turn sign-in on again](#turn-sign-in-on-again). Otherwise:

1. Make a new hash:

   ```sh
   docker compose exec patchbay patchbay hash-password
   ```

1. Put the `PATCHBAY_PASSWORD_HASH` line that it prints in place of the old
   `PATCHBAY_PASSWORD_HASH` or `PATCHBAY_PASSWORD`. In `compose.override.yaml`, write it as
   `PATCHBAY_PASSWORD_HASH: <hash>`, with each `$` as `$$`.

1. For the env file, run `docker compose restart patchbay poller`. For `compose.override.yaml`, run
   `docker compose up -d`.

Don't only remove the variable: on some older installs, that turns sign-in off.

## Set how long a sign-in lasts

A sign-in lasts 30 days. To change that, open **Settings > Sign-in**, and choose from 12 hours to 1
year under **Sign-in lifetime**. Then select **Save**.

- A shorter lifetime ends older sign-ins at once, yours too if it's older.
- A longer lifetime applies from the next sign-in.
- Without HTTPS, anyone who copies the sign-in cookie on your network is signed in until it expires.
  [Use HTTPS](https.md), or choose 30 days or less.

`PATCHBAY_SESSION_HOURS`, from 1 to 8760, sets another value and turns the control off.

## Sign out everywhere

If you lose a device that was signed in, or someone gets a copy of a backup, open **Settings >
Sign-in**, and select **Sign out everywhere**. It ends every sign-in, yours too.

## Keep the password in the env file

You can set the password in [patchbay's env file](stack.md#edit-patchbays-env-file) in place of the
**Settings** page:

```sh
PATCHBAY_PASSWORD_HASH=<the hash that patchbay hash-password prints>
```

Then run `docker compose restart patchbay poller`, and sign in with the new password.

The env file wins over a password that you set in patchbay, and turns off the controls on
**Settings**. `PATCHBAY_PASSWORD` takes the password as plain text, but the hash is safer.

## Turn sign-in off

Only do this on a network where you trust everyone. Without sign-in, anyone who can open patchbay
sees your configs and network, and by default **Settings** can't change data sources, devices, or
credentials.

In [patchbay's env file](stack.md#edit-patchbays-env-file), set both of these, with the names that
you open patchbay by, and run `docker compose restart patchbay poller`:

```sh
PATCHBAY_AUTH=none
PATCHBAY_ALLOWED_HOSTS=patchbay.example.net,192.0.2.10
```

The second line keeps [other web pages](https.md#limit-the-names-that-patchbay-answers-to) from using
patchbay through your browser.

### Turn sign-in on again

1. Delete the `PATCHBAY_AUTH` line from the env file, and run `docker compose restart patchbay poller`.
1. Unless the env file sets a password, run `docker compose exec patchbay patchbay access set-password`.
   Without a password, sign-in can stay off.
1. Open patchbay in a private window, and check that it asks for the password.

This is also the way back in if a sign-in provider doesn't work.

## Sign in with a provider (OIDC)

patchbay works with any OpenID Connect provider, such as Authentik, Keycloak, or Microsoft Entra ID.

1. At the provider, make a client for patchbay. Set the redirect URL to your address for patchbay,
   followed by `/auth/oidc/callback`, such as `https://patchbay.example.net/auth/oidc/callback`.

1. In [patchbay's env file](stack.md#edit-patchbays-env-file), set these:

   ```sh
   PATCHBAY_AUTH=oidc
   PATCHBAY_OIDC_CLIENT_ID=patchbay
   PATCHBAY_OIDC_CLIENT_SECRET=<secret>
   PATCHBAY_OIDC_AUTH_URL=https://id.example.net/authorize
   PATCHBAY_OIDC_TOKEN_URL=https://id.example.net/token
   PATCHBAY_OIDC_USERINFO_URL=https://id.example.net/userinfo
   PATCHBAY_OIDC_ALLOWED=you@example.net
   ```

1. Run `docker compose restart patchbay poller`, and sign in. If patchbay doesn't start,
   `docker compose logs patchbay` names the variable that's missing.

> **Set `PATCHBAY_OIDC_ALLOWED`.** Without it, every account at the provider can sign in. **Don't set
> `PATCHBAY_TLS_VERIFY=0` with OIDC:** someone on the network could then sign in as anyone. For a private
> certificate authority, set it to the path of a CA file.

| Variable | Default | What it sets |
|---|---|---|
| `PATCHBAY_OIDC_CLIENT_ID`, `_CLIENT_SECRET`, `_AUTH_URL`, `_TOKEN_URL` | Required | The client, and the provider's authorization and token addresses |
| `PATCHBAY_OIDC_USERINFO_URL` | The ID token's claims | Where patchbay reads who signed in |
| `PATCHBAY_OIDC_ALLOWED` | Anyone | The identities that can sign in, separated by commas. Removing one ends its sign-ins |
| `PATCHBAY_OIDC_IDENTITY_PATH` | `email` | The claim that names a person, such as `preferred_username` or `sub` |
| `PATCHBAY_OIDC_SCOPES` | `openid email profile` | The scopes that patchbay asks for |
| `PATCHBAY_OIDC_REDIRECT_URL` | From the address that you use | The exact redirect URL, if the provider refuses the default |

With the default `email`, patchbay accepts only an address that the provider marks as verified. Microsoft
Entra ID and GitHub don't mark it. For Entra ID, set `PATCHBAY_OIDC_IDENTITY_PATH` to
`preferred_username` or `sub`, and for GitHub, to `login`. List those values in `PATCHBAY_OIDC_ALLOWED`.
