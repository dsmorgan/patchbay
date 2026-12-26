# Use HTTPS or a reverse proxy

At first, patchbay serves plain HTTP. Anyone who can watch your network traffic can then read your
password and what the pages show. To use HTTPS, choose one:

- [**patchbay's own HTTPS**](#use-patchbays-own-https), if you have a certificate, or a tool that
  gets one.
- [**A reverse proxy**](#use-a-reverse-proxy), if you already run one, or want it to make the
  certificate.

Both need a name for patchbay, such as `patchbay.example.net`, that your router or DNS server points
at this host. The commands are for Docker Compose, where `compose.yaml` is. If
`compose.override.yaml` already has a `patchbay` service, add the keys to it, as
[Change a service](stack.md#change-a-service) shows.

## Use patchbay's own HTTPS

1. Put your certificate chain and private key, in PEM format, in the `data` volume:

   ```sh
   docker compose run --rm --no-deps -T --entrypoint sh patchbay \
     -c 'umask 077; mkdir -p /data/tls; cat > /data/tls/fullchain.pem' < fullchain.pem
   docker compose run --rm --no-deps -T --entrypoint sh patchbay \
     -c 'umask 077; mkdir -p /data/tls; cat > /data/tls/privkey.pem' < privkey.pem
   ```

1. Add this to `compose.override.yaml`, and run `docker compose up -d`:

   ```yaml
   services:
     patchbay:
       environment:
         PATCHBAY_TLS: direct
         PATCHBAY_TLS_CERT: /data/tls/fullchain.pem
         PATCHBAY_TLS_KEY: /data/tls/privkey.pem
   ```

1. Open `https://patchbay.example.net:8113`, with your name. Plain HTTP no longer works on that port.

To renew the certificate, run the two commands in step 1 again. patchbay loads the new files within
about a minute, with no restart, so a renewal hook of a tool such as certbot or acme.sh can do it.

If patchbay doesn't start, run `docker compose logs patchbay`. `PATCHBAY_TLS=direct needs ...` means
that a path is wrong.

With Podman, put the files in with these commands, with `X.Y.Z` set to the release that you run:

```sh
podman run --rm -i -v patchbay-data:/data --entrypoint sh ghcr.io/dsmorgan/patchbay:X.Y.Z \
  -c 'umask 077; mkdir -p /data/tls; cat > /data/tls/fullchain.pem' < fullchain.pem
podman run --rm -i -v patchbay-data:/data --entrypoint sh ghcr.io/dsmorgan/patchbay:X.Y.Z \
  -c 'umask 077; mkdir -p /data/tls; cat > /data/tls/privkey.pem' < privkey.pem
```

Set the three
variables in `~/.config/patchbay/.env`, one `NAME=value` on each line, and run
`systemctl --user restart patchbay`.

## Use a reverse proxy

This example runs [Caddy](https://caddyserver.com/) beside patchbay. If another program on this host
already uses port 80 or 443, such as the UI of a NAS, use that program's reverse proxy, or patchbay's
own HTTPS.

1. In the `.env` beside `compose.yaml`, set `PATCHBAY_BIND=127.0.0.1`, so that the network can't
   reach the plain HTTP port.

1. Create `Caddyfile`, with your name for patchbay:

   ```text
   patchbay.example.net {
       tls internal
       reverse_proxy patchbay:8080
   }
   ```

   `tls internal` signs the certificate with Caddy's own authority. Delete the line only if the name
   is public and the internet can reach this host on port 80 or 443. Don't open a port only for this.

1. Add this to `compose.override.yaml`, and run `docker compose up -d`:

   ```yaml
   services:
     caddy:
       image: caddy:2
       ports: ["80:80", "443:443"]
       volumes:
         - ./Caddyfile:/etc/caddy/Caddyfile:ro
         - caddy_data:/data
       restart: unless-stopped

   volumes:
     caddy_data:
   ```

1. With `tls internal`, your browser warns until you add Caddy's authority to the trusted certificates
   of each device. Copy it out:

   ```sh
   docker compose cp caddy:/data/caddy/pki/authorities/local/root.crt .
   ```

1. Open `https://patchbay.example.net`, with your name. The IP address doesn't work here.

### Set up another proxy

- **Send requests to** `http://127.0.0.1:8113` if the proxy runs on this host, or to port 8113 of this host if
  it doesn't. For a proxy on another host, leave `PATCHBAY_BIND` unset.
- **Pass on the browser's host name,** with its port if the address has one, in the `Host` or
  `X-Forwarded-Host` header. Caddy and Traefik do this by default. nginx doesn't, so set this beside
  `proxy_pass`:

  ```nginx
  proxy_set_header Host $http_host;
  proxy_set_header X-Forwarded-Proto $scheme;
  ```

- **Set `X-Forwarded-Proto`,** so that patchbay knows that the browser uses HTTPS.
- **Serve patchbay at the root of a name.** A path such as `/patchbay/` doesn't work.
- **Allow large uploads** if you plan to [restore a backup](backup.md#move-to-a-new-host) on the
  setup page. nginx stops at 1 MB unless you raise `client_max_body_size`.

## Limit the names that patchbay answers to

Set `PATCHBAY_ALLOWED_HOSTS` if sign-in is off. Without it, a web page that you visit can point its
own name at patchbay's address, and use patchbay through your browser. **Ops** warns you about this.
With sign-in on, you don't need it.

List every name and address that you open patchbay by, separated by commas, in
[patchbay's env file](stack.md#edit-patchbays-env-file):

```sh
PATCHBAY_ALLOWED_HOSTS=patchbay.example.net,192.0.2.10
```

Then run `docker compose restart patchbay poller`. The warning on **Ops** goes away.

- An entry without a port matches any port. An entry with one, such as
  `patchbay.example.net:8113`, needs the port that the browser uses.
- `localhost`, `127.0.0.1`, and `::1` always work.
- Behind a proxy, list the public name. If the proxy sends another name in `Host`, list that too.

## If patchbay refuses a request

| Answer | Cause | Fix |
|---|---|---|
| `400`, `host not allowed` | The name in the address isn't in `PATCHBAY_ALLOWED_HOSTS` | Add the name, without a port |
| `403`, `cross-origin request rejected` | The proxy doesn't pass on the browser's host name | [Set the `Host` header](#set-up-another-proxy), with the port |
