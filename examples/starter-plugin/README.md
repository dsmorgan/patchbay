# patchbay starter plugin

A complete [patchbay](https://github.com/dsmorgan/patchbay) plugin that you can
copy. It reads a made-up network controller, which is included: switches and
access points, their ports and uplinks, and wireless clients. You can try all of
it with no real gear.

[Writing a collector](https://github.com/dsmorgan/patchbay/blob/main/docs/collectors.md)
is the reference for everything that the code does.

| File | What it is |
|---|---|
| `pyproject.toml` | the package, and the entry point that patchbay finds it by |
| `src/patchbay_starter/__init__.py` | the collector |
| `made_up_server.py` | the made-up controller |
| `tests/test_starter.py` | the tests |
| `Dockerfile` | patchbay's image with the plugin in it |
| `LICENSE` | the MIT notice that stays with the copied code |

It needs patchbay 0.53.0 or later.

**What it connects to:** only the address that you enter, with `GET` requests
that carry your token. A plugin is trusted code, which can read everything that
patchbay can, so say in your README what yours connects to.

## Copy it

Copy this folder to a repository of your own. Nothing in it points back to
patchbay's.

```sh
git clone --depth 1 https://github.com/dsmorgan/patchbay
cp -R patchbay/examples/starter-plugin patchbay-acme
cd patchbay-acme
```

Run the rest of the commands in this folder, unless a step says otherwise.

**Keep the license notice.** The code is under patchbay's MIT license, which requires
that its copyright and permission notice stay with every copy, or large part, of
it. Keep the `LICENSE` file, also in what you publish. You can add your own
copyright line above the existing one for your changes.

## Rename it

For a product called Acme, change these. A name is 1 to 40 lowercase letters,
digits, and hyphens, and [some are
taken](https://github.com/dsmorgan/patchbay/blob/main/docs/collectors.md#names-you-cant-use).

1. `pyproject.toml`: the project's `name` (`patchbay-acme`) and `description`.
1. `pyproject.toml`: the entry point, `acme = "patchbay_acme:AcmeCollector"`.
1. `pyproject.toml`: the folder under `packages`, `src/patchbay_acme`.
1. The folder `src/patchbay_starter`: rename it to `src/patchbay_acme`.
1. `__init__.py`: the class name (`AcmeCollector`), `name`, `title`, `vendor`,
   the `example` address, and the text at the top.
1. `tests/test_starter.py`: replace **every** one of these. Rename the file too.
   - `patchbay_starter` with `patchbay_acme`
   - `StarterCollector` with `AcmeCollector`
   - `source = "starter"` with `source = "acme"`
   - `STARTER_TOKEN_SECRET` with `ACME_TOKEN_SECRET`
1. Optional: the made-up devices and clients. Replace `starter-` with `acme-` in
   `made_up_server.py` **and** in the tests, which expect those names.
1. This README.
1. If you ran the tests before, remove the old package and install the new one:

   ```sh
   .venv/bin/pip uninstall -y patchbay-starter
   .venv/bin/pip install -e ".[test]"
   ```

Choose the name before anyone installs the plugin: the stored settings and
everything that it reported are under it.

## Change what it reads

1. Set [`kind`](https://github.com/dsmorgan/patchbay/blob/main/docs/collectors.md#what-kind-of-source-it-is)
   to what your product is.
1. List what you need from the user in [`settings_fields`](https://github.com/dsmorgan/patchbay/blob/main/docs/collectors.md#declare-your-settings).
1. In `_read`, ask your product's API. Send only reads.
1. In `collect`, [write what you read](https://github.com/dsmorgan/patchbay/blob/main/docs/collectors.md#writing-into-the-model).
   Read everything first, then write, and never write SQL.
1. Make `made_up_server.py` answer as your product does, with made-up data. Never
   commit real addresses, names, or tokens.

## Test it

You need Python 3.11 or later, and patchbay 0.53.0 or later. Install patchbay from its repository first: the
package named `patchbay` on PyPI is another project's.

```sh
python3 -m venv .venv
.venv/bin/pip install "patchbay @ git+https://github.com/dsmorgan/patchbay"
.venv/bin/pip install -e ".[test]"
.venv/bin/python -m pytest
```

To test against one release, add `@v` and its version to the address, such as
`…/patchbay@v1.0.0`.

## Install it with Docker

You need patchbay [installed with
Compose](https://github.com/dsmorgan/patchbay/blob/main/docs/deployment.md), with
sign-in on, at 0.53.0 or later. Run the `docker compose` commands below in the
folder with `compose.yaml`.

1. Build your plugin's wheel with patchbay's image, into `plugins`:

   ```sh
   mkdir -p plugins
   docker run --rm --user "$(id -u):$(id -g)" \
     -v "$PWD:/src:ro" -v "$PWD/plugins:/out" \
     --entrypoint sh ghcr.io/dsmorgan/patchbay:latest \
     -c 'cp -R /src /tmp/src && uv build --no-cache --wheel -o /out /tmp/src'
   ```

1. Copy `plugins/*.whl` into the `plugins` folder beside `compose.yaml` (with
   the wheel of any dependency that patchbay doesn't ship). For the made-up
   controller, copy `made_up_server.py` there too.
1. Add the `compose.override.yaml` lines from [Install a
   plugin](https://github.com/dsmorgan/patchbay/blob/main/docs/deployment.md#install-a-plugin).
1. Start it; the image installs the wheels offline at startup:

   ```sh
   docker compose up -d
   ```

To try it with the made-up controller, start that beside patchbay:

```sh
docker compose run -d --no-deps --name starter-server \
  -v "$PWD/plugins/made_up_server.py:/srv/made_up_server.py:ro" \
  --entrypoint python patchbay /srv/made_up_server.py --host 0.0.0.0
```

Remove it with `docker rm -f starter-server`.

## Install it with Podman

You need patchbay [installed with the Podman
units](https://github.com/dsmorgan/patchbay/blob/main/docs/podman.md), at 0.53.0
or later. Build the wheel into `~/patchbay-plugins`:

```sh
mkdir -p ~/patchbay-plugins
podman run --rm --userns=keep-id:uid=10001,gid=10001 \
  -v "$PWD:/src:ro,z" -v "$HOME/patchbay-plugins:/out:z" \
  --entrypoint sh ghcr.io/dsmorgan/patchbay:latest \
  -c 'cp -R /src /tmp/src && uv build --no-cache --wheel -o /out /tmp/src'
```

Follow [Install a
plugin](https://github.com/dsmorgan/patchbay/blob/main/docs/podman.md#install-a-plugin)
to mount that folder in the patchbay units. For the made-up controller, copy
`made_up_server.py` there too, then start it on patchbay's network with
patchbay's image:

```sh
podman run -d --name starter-server --network patchbay-default \
  -v "$HOME/patchbay-plugins/made_up_server.py:/srv/made_up_server.py:ro,z" \
  --entrypoint python "ghcr.io/dsmorgan/patchbay:${VERSION:-latest}" \
  /srv/made_up_server.py --host 0.0.0.0
```

Remove it with `podman rm -f starter-server`.

## Add its settings

1. Open **Settings > Sources**, and select **Add a source**.
1. Choose **Starter controller**.
1. For the made-up controller, enter the address `http://starter-server:8000` and
   the token `made-up-token`.
1. Select **Test connection**, and then save.
1. Poll: on **Ops**, or wait for the next poll. The devices `starter-sw1`,
   `starter-ap1`, and `starter-ap2` appear on the map.

If the plugin isn't in the list, **Settings > Sources** says why it didn't load.
