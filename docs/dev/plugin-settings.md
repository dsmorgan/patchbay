# Settings and packaging for plugins

How a plugin gets its settings, how to package it, and what happens when it fails. This is part of
the [plugin contract](../collectors.md).

## Declare your settings

List what your plugin needs, and patchbay shows the form under **Settings > Data sources**, stores
the values, encrypts the secrets, and gives them to you:

```python
from patchbay.limits import poll_client
from patchbay.plugin_settings import Address, Secret, Switch

class AcmeCollector:
    name = "acme"
    title = "Acme IPAM"
    contract_version = 4
    settings_fields = (
        Address("address", "Address", example="https://acme.example.net"),
        Secret("token", "API token", help="Create a read-only token in Acme."),
        Switch("archived", "Read archived subnets too"),
    )

    def _subnets(self, settings):
        mine = settings.values_for(self.name)
        with poll_client(settings, self.name, timeout=20) as client:
            r = client.get(f"{mine['address']}/subnets", headers={"X-Token": mine["token"]})
            r.raise_for_status()
            return r.json()

    def test_connection(self, settings):        # optional
        self._subnets(settings)

    def collect(self, settings, conn): ...
```

`settings.values_for(self.name)` is a read-only mapping from each field's name to its value: `True`
or `False` for a `Switch`, text for the rest, and `None` for one that isn't set. It's empty until
someone sets your source up, and `collect` runs only when every required field has a value.

| Field | What it takes |
|---|---|
| `Address` | a URL that starts with `http://` or `https://`, without a login. With `bare=True`, a name or an IP address, with an optional port |
| `Text` | one line of text |
| `Choice` | one of `options`, a dict from each value to what the form calls it |
| `Switch` | on or off |
| `Secret` | a password or a token, or a user name that you don't want shown |

Each takes a `name` (lowercase letters, digits, and underscores, starting with a letter) and a
`label`. By keyword, it takes `help`, `required` (`True` unless you say otherwise; not for a
`Switch`), and `default` (not for a `Secret`). `Address` and `Text` also take an `example`. All of
it is plain text. patchbay doesn't load a plugin with a declaration that it can't use, and
**Settings > Sources** says which setting is wrong and why.

- **patchbay reads your attributes once**, when it loads the plugin: the name, kind, title, and
  fields. A later change to one does nothing.
- **Don't read settings from environment variables.** They aren't part of the contract, and patchbay
  can't show, encrypt, or mask a value that it doesn't know about. For an install that is managed
  from files, the operator names a variable for each secret under `secret_env` in [the settings
  file](../settings-file.md), and your plugin doesn't read it.
- **Every source gets a certificate check** beside your fields, so don't declare one. `poll_client`
  applies it. For another client, pass `verify=settings.verify_for(self.name)`. Don't follow
  redirects, which can carry the credential to another server.
- **patchbay asks for the secrets again when any other setting changes**, or the certificate check
  does. It can't tell which of your settings decide where a secret goes.

### Test the connection

`test_connection` runs behind the **Test connection** button, in a process of its own that has only
your source's values. Without this method, there is no button.

Use `poll_client`, which then has tighter limits: 15 seconds in all, and 10 MB. Return when the
source answers as it should, and raise when it doesn't. patchbay words the message from the
exception's class and HTTP status, and shows nothing of its text. A `ValueError` means that
something else answered.

### What patchbay masks

A secret that comes back from the server is masked in the raw payloads that you save and in the
lines that a poll prints: as it is, as a URL, Python, and JSON spell it, and in a Basic header's
base64. In `db.save_config`, the whole text that holds the secret becomes a stamp.

A secret of fewer than 3 characters isn't masked, because that would remove ordinary text. The limit
is 4 characters in the support bundle, and 5 bytes in base64. patchbay doesn't recognize a hash of a
secret, or another encoding. Don't write a secret to any other table, or in your summary.

### Change the fields in a later version

The stored values stay as they are when a later version of your plugin declares other fields:

| Your new version | What happens |
|---|---|
| adds an optional field, or one with a default | nothing: it has its default |
| adds a required field without a default | the poll fails, and says which field to fill in |
| removes a field | the value stays, marked as not in use, and works again if you go back |
| changes a type | the value is used if the new type takes it. If not, someone must fill it in |
| turns a `Text` into a `Secret` | patchbay encrypts the value, and removes it as text from the settings and their history |
| turns a `Secret` into a `Text` | the field is empty. The old secret stays encrypted, and is never shown |

## Package the plugin

```toml
# pyproject.toml of patchbay-proxmox
[project.entry-points."patchbay.collectors"]
proxmox = "patchbay_proxmox:collector"       # instance or zero-arg factory
```

The entry point names an instance, a class, or a function without arguments that returns the
instance. patchbay finds the package at startup, once it's installed next to patchbay: with
`pip install` in the same Python environment, or with the container, as a wheel in the folder
mounted at `/plugins` or in a small image of your own. [Install a plugin](../plugins.md) has the
steps. **Settings > Sources** lists a wheel that didn't install, with the reason.

- List what your package needs, but don't pin a library that patchbay uses to one version, or the
  two can't be installed together. See [Python and libraries](#python-and-libraries).
- Don't list `patchbay` itself. The package of that name on PyPI is another project's, and pip could
  install it. A plugin always runs where patchbay is installed already.
- If your module calls `register()` for more collectors than the one that the entry point names,
  each has its own settings and **Test connection**.

**A plugin is trusted code.** It runs inside patchbay, with everything that patchbay can read: the
database, the key file, and every other source's address and credential. Say in your README what it
connects to.

### Python and libraries

Your plugin runs on the Python and the libraries in patchbay's image. From patchbay 1.0:

- **`httpx` stays for all of 1.x,** with the calls that 1.0's version has.
- **No other library in the image is part of the contract.** Any release can update or remove one. If
  you import one, list it as a dependency, and tell people to put its wheel in the plugin folder too.
  patchbay uses that wheel only when the image doesn't have the library.
- **Python can move up in a minor release,** never in a patch release, and the upgrade notes say so. A
  wheel for any Python, such as `py3-none-any`, keeps working if your code does. Build a
  compiled wheel again, unless it uses Python's stable ABI (`abi3`).

## When a plugin fails

**Settings > Sources** lists each plugin with its entry point, whether it loaded and is polled, and,
for one that didn't load, why. patchbay doesn't load a plugin that:

- raises when it's imported or created
- has no `collect` method or no `settings_fields`
- takes a [name that it can't have](../collectors.md#names-you-cant-use), or sets a `kind` that
  isn't [in the table](../collectors.md#what-kind-of-source-it-is)
- was written for [a newer contract, or one that's too old](../collectors.md#contract-versions)

The rest of the poll goes on. If someone saved settings for a plugin that isn't installed anymore,
or that doesn't load, its source stays in the poll and fails, until they install the plugin again or
delete the source on **Settings**. One whose `configured()` raises, or calls `sys.exit()`, isn't
polled until the check works again. A `collect()` that calls `sys.exit()` counts as a failed poll of
your source, like any other exception.

**The message of an exception that `collect()` raises shows** in the log and on **Ops**. patchbay
masks the secrets that you declare in `settings_fields` and logins in URLs there, and nothing else.
Keep any other credential out of it: an HTTP library's own message can have the whole URL, with a
token in its query. For an error while your plugin loads, one in `configured()`, and a `sys.exit()`,
the log and the page name the exception's class and never its message.

## Move from version 3 or earlier to 4

1. Set `contract_version = 4`.
1. Declare every setting in [`settings_fields`](#declare-your-settings), and read it with
   `settings.values_for(self.name)`, and not from environment variables. If there are none, set
   `settings_fields = ()`.
1. Map your source's statuses to the ones in [the fields](plugin-model.md#the-fields), such as
   `online` to `up`, and `offline` to `down`. Any other word raises.
1. Pass `None` for a number that you don't have. `""` and `"auto"` raise.
1. Pass times in seconds. One in microseconds or nanoseconds raises, and so does a time more than a
   day in the future in `db.record_rates` and `db.record_boot`.
1. Tell your users to install the new version right after they upgrade patchbay. patchbay 0.50.0
   doesn't load a version 4 plugin, and 0.51.0 and later don't load an earlier one. Until both are
   upgraded, your source isn't polled: after about 2 hours its links expire, and alerts for its
   devices can open.
