# Config history for plugins

`db.save_config` adds a device's config to the history on **Configs**, if it changed, and returns
whether it did. This is part of the [plugin contract](../collectors.md).

```python
db.save_config(conn, source=NAME, device="fw1", document=config,
               keep=settings.config_keep)
```

| Argument | Value |
|---|---|
| `document` | a dict or a list, nested up to 100 levels, or text that holds a JSON object or array. Any other text raises `TypeError`. `None` means that you couldn't read the config, and stores nothing |
| `keep` | the setting **Config versions to keep**. The call deletes your older revisions of that device past it |
| `secrets` | optional: more field names that are secrets in your source, such as `["pin"]`. It never turns a rule off |
| `message`, `author` | optional: what the change was, and who made it. A text that names a secret is replaced whole, such as `Change the password` |

- **Parse XML, YAML, or a CLI config into a dict or a list first**, because patchbay needs the
  structure to find the secrets.
- The order of an object's keys isn't a change. The order of a list is.
- Leave out what changes on its own, such as a counter, a lease, or the time of the export. Each
  revision after the first raises the **config-changed** alert.
- A device can have a history from more than one source. Each is compared only with its own last
  revision. When someone removes your plugin, its history stays.

## What patchbay hides

patchbay replaces each secret that it recognizes with a keyed stamp before it stores anything, so a
changed password still shows as a change. It hides:

- everything below a key such as `password`, `psk`, or `api_key`
- everything beside something that names one, as in `{"name": "password", "value": "…"}`,
  `{"path": "/wifi/psk", "new": "…"}`, or `{"is_secret": true, "value": "…"}`
- every later item in a list, as in `["set", "password", "…"]`
- all of a key or a text that names a secret, as in `password 1234`, because patchbay can't tell
  which part is the secret. Text such as `aaa authentication login default` goes too
- logins and tokens in URLs, and a text that holds a key block, a hash, or a token with a form of
  its own: a JSON Web Token, a GitHub token, an AWS access key ID, or `Basic` with a login in base64
- every text that holds one of your plugin's declared secrets, but only during a poll. A call from
  anywhere else, such as your own script, doesn't know them

**It hides more than the secrets.** In an object with a key such as `value`, `data`, `content`,
`default`, or `settings`, one name of a secret at any depth hides the whole object. The same goes
for a `name`, `type`, or `option` that names one, and for a `path`, `tag`, `prompt`, or `columns`
whose text does. So don't pass a config whose sections are called that at the top: rename them, or
call `db.save_config` with the sections in a list. A hidden value still shows as a change.

**What patchbay recognizes can change in any release**, also after 1.0. The rules here aren't part
of the contract. If you know of a secret, remove it or name its field in `secrets`, even if patchbay
hides it today.

## What stays readable

What nothing names stays readable. Remove it before the call, or name its field in `secrets`.
Examples:

- a password under the key `note`
- a login without a scheme, such as `admin:…@host`
- names and values in separate rows or lists, such as `[["user", "password"], ["admin", "…"]]` or
  `[["psk"], "…"]`
- an item before the name, in a list of three or more
- a value in one object whose name is in another, such as `[{"name": "password"}, {"value": "…"}]`
- a value beside a command or a description that names it, such as
  `{"cmd": "set password", "arg": "…"}`. If the value's key is `value`, `data`, or the like,
  patchbay hides it
- what is beside `custom_fields`, NetBox's name for a device's own fields, when a field in it holds
  a secret as text. patchbay hides only that field, as in
  `{"custom_fields": {"snmp_community": "…"}, "serial": "readable"}`
- what is beside `"type": "pass"`, which is a firewall's rule, and the word `authoritative`
- a name in another language or alphabet, such as `Kennwort`
- a command's short option, such as `-p`
