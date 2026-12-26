# Troubleshoot

Start with **Ops**, and go further down only if it doesn't answer the question.

| Problem | Go to |
|---|---|
| You forgot the password | [Reset a lost password](sign-in.md#reset-a-lost-password) |
| `400` or `403` in the browser | [If patchbay refuses a request](https.md#if-patchbay-refuses-a-request) |
| patchbay doesn't start after an upgrade | [Upgrade](upgrade.md#if-patchbay-doesnt-start-after-an-upgrade) |
| `running as uid 10001, which cannot use` in the log | [Fix a permission error](files.md#fix-a-permission-error) |
| patchbay can't read saved credentials | [If the key file is missing or wrong](backup.md#if-the-key-file-is-missing-or-wrong) |

## Look at Ops

- **Collect** shows the last poll of each source. `[fail]` means that patchbay couldn't read the source,
  and keeps the data that it had. `[warn]` means that it read the source, but something needs a look.
- **Status** has a card for each engine that the stack runs. **Details** on a card says what's wrong, and
  shows the command to run next. A gray light means that patchbay can't tell, not that something is wrong.

**Test connection** on **Settings > Sources** checks one source at a time.

## Read the logs

Where `compose.yaml` is, run this with the name of the service: `patchbay`, `poller`, `monitor`, or
`config-backup`:

```sh
docker compose logs --tail 100 poller
```

With Podman, [Check health](podman.md#check-health) has the commands.

## Get help

On **Ops > Status**, select **Download a support bundle**. You must be signed in. It's one file with
versions, engine health, recent errors, and your settings, without credentials or configs. It does have
names and addresses from your network, so read it before you attach it to an
[issue](https://github.com/dsmorgan/patchbay/issues).

## Open the LibreNMS UI

patchbay doesn't need it, but the UI of the stack's LibreNMS can help you find a problem. It opens only on the
Docker host itself, and only with Docker Compose.

1. Start the proxy, and read its password in the log. Each start makes a new one, so use the last line:

   ```sh
   docker compose --profile debug up -d debug-proxy
   docker compose logs debug-proxy
   ```

1. If your browser is on another machine, open an SSH tunnel from there. Keep the port numbers as they are:

   ```sh
   ssh -L 8000:127.0.0.1:8000 user@docker-host
   ```

1. Type `http://127.0.0.1:8000` in the browser, and sign in to the proxy as `debug` with that password. The
   proxy refuses a link from another page.

1. LibreNMS then asks for its own login. If you have none, make a temporary one, which asks you for a password:

   ```sh
   docker compose exec -u librenms monitor lnms user:add --role=admin debug-admin
   ```

1. When you finish, delete that user under **Manage Users** in LibreNMS, and close the proxy:

   ```sh
   docker compose rm -sf debug-proxy
   ```

The proxy also stops by itself after two hours. Close it before you run `docker compose down`, which can
otherwise leave it running. On Docker Engine before 28, other machines on the same network can reach the port,
and only the password keeps them out.

The stack's Oxidized has no web page to open. Its configs are on **Configs**.

If you want the LibreNMS UI all the time, [publish its port](stack.md#change-a-service) yourself. No proxy
password protects it then:

```yaml
services:
  monitor:
    ports:
      - "127.0.0.1:8000:8000"
```

## A source is too slow or too large

A source that goes over a limit fails its poll, and the log names the limit, such as
`[fail] oxidized: no complete answer within 60 seconds`. patchbay keeps the source's data from the last good
poll, and goes on with the next one. You can't change these limits:

| During a poll | Limit |
|---|---|
| One complete answer | 60 seconds |
| Everything from one source | 10 minutes |
| The size of one answer | 50 MB, or 20 MB from vCenter |
| The size of all answers from one source | 100 MB |

Look for the cause in the source: a server that is overloaded, or a network that drops packets.

If a source, usually a plugin, hangs for 20 minutes, patchbay ends the poll and leaves that source out for an
hour. To try it sooner, set `NAME` to its name in the log:

```sh
docker compose exec poller patchbay poll --source NAME
```

With Podman, run `podman exec patchbay-poller patchbay poll --source NAME`.

If a poll that you started on **Ops** hangs, run `docker compose restart patchbay`.

## The database is missing or can't be read

- **Every page says that the database is missing.** Its file went away while patchbay ran. Put it back, or
  [restore a backup](backup.md#restore). Don't restart first: a restart without a database starts a new, empty
  one.
- **Ops says "Could not read the settings".** The database is locked or damaged. If that lasts longer than one
  poll, [restore a backup](backup.md#restore).

## After a power loss

You don't need to do anything. If patchbay was writing when the power went, the next start undoes the unfinished
write, and logs `undid a write to ... that was cut off`.

**Never delete or rename `patchbay.db-journal`.** The undo needs it, and without it the database can be damaged.
If you copy the database file by hand while patchbay is stopped, copy that file with it.

If patchbay logs `[fail]` because it can't undo the write, it can't write to the folder. Fix the full disk, the
read-only mount, or the [permissions](files.md#fix-a-permission-error), and start it again.
