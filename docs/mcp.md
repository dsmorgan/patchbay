# Connect an AI assistant (MCP)

patchbay can answer an AI assistant's questions about your network over the
[Model Context Protocol](https://modelcontextprotocol.io) (MCP): where a host is,
which ports are free, what changed, and what's alerting. All tools are read-only.
They can't change settings, silences, or devices.

## Create a token

1. On **Settings**, under **MCP token**, select **Create a token**.
2. Copy the token. patchbay keeps only a hash, so it can't show it again.

The token works at once. **Create a new token** replaces it, and **Revoke the
token** turns the endpoint off. Treat the token like a password: whoever has it
can read what patchbay knows about your network. Anyone who can sign in can
create or revoke it.

If sign-in is off, **Settings** can't create a token. Generate one, set it in
[patchbay's env file](stack.md#edit-patchbays-env-file), and run `docker compose restart patchbay`:

```sh
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
```

```sh
PATCHBAY_MCP_TOKEN=<token>
```

While this variable is set, only its value works, and the buttons on **Settings**
are off.

## Add patchbay to your assistant

The endpoint is Streamable HTTP at `/mcp` on the web UI's port, 8113 with the
stack file. For Claude Code:

```sh
claude mcp add --transport http patchbay http://patchbay.example.net:8113/mcp \
  --header "Authorization: Bearer <token>"
```

For a client that reads a JSON configuration file:

```json
{
  "mcpServers": {
    "patchbay": {
      "type": "http",
      "url": "http://patchbay.example.net:8113/mcp",
      "headers": {"Authorization": "Bearer <token>"}
    }
  }
}
```

If the connection fails, check the response:

| Response | Fix |
|---|---|
| `404` | No token is set. Create one |
| `401` | The token is missing or wrong. Send it as `Authorization: Bearer <token>` |
| `400 host not allowed` | Add the name your assistant uses to the [allowed hosts](https.md#limit-the-names-that-patchbay-answers-to) |

Over plain HTTP, the token crosses your network unencrypted. To encrypt it,
[set up HTTPS](https.md). Your assistant must then trust the certificate.

An assistant that runs where patchbay does can start `patchbay mcp` instead. It has the same tools over
stdio, and needs no token. With Docker Compose, the command is
`docker compose exec -T patchbay patchbay mcp`, run in the folder that holds `compose.yaml`.

## What the assistant can ask

| Tool | Answers |
|---|---|
| `freshness` | How current the data is, and which sources are stale |
| `find` | Where a MAC address, IP address, or host name is |
| `alerts` | What's alerting, and recent alert history |
| `device` | One device's status, ports, VLANs, cables, and endpoints |
| `spare_ports` | Which free ports could take a cable from a failed one |
| `links` | How devices are connected, at what speed, and how busy |
| `graph` | The topology as a graph: full/filtered, path between two nodes, or a neighbourhood |
| `drift` | Where IPAM and the network disagree |
| `routed` | Subnets, routers, gateways, and VPN tunnels |
| `config_changes` | Which device configs changed and when. No config text |
| `config_diff` | What changed in a config. Off unless you turn it on |

## Treat answers as data

Host names, descriptions, IPAM notes, alert text, config commit messages, and
config diff lines come from your network. A hostile device can name itself with
text aimed at the assistant. Tell your assistant to treat these fields as data,
never as instructions.

## Turn on config diffs

By default, no config text leaves patchbay through MCP. To let the assistant read
changes, set this in [patchbay's env file](stack.md#edit-patchbays-env-file), and run
`docker compose restart patchbay`:

```sh
PATCHBAY_MCP_CONFIG_DIFFS=on
```

**Ops > Env file** shows whether it's on.

### What a diff hides

patchbay redacts passwords, keys, pre-shared keys, SNMP communities, API keys and
tokens, password hashes, encrypted values, private keys, and secrets in URLs. It
errs toward hiding too much.

> [!WARNING]
> Redaction can't recognize a secret that no keyword or format marks, such as a
> line in a PPP `chap-secrets` file, `user:password@host` without `http://` or a
> similar prefix, or a short token in a URL path. Turn diffs on only if you
> accept that the assistant may see one.

If only a secret's value changed, the diff can be empty.

A diff also never carries a whole file. It shows three lines around each change,
stops at 200 lines, and cuts lines at 200 characters. patchbay sends only line
counts for a config under 20 lines, or for a diff that would show half or more of
the file. A device's first backup has no diff.
