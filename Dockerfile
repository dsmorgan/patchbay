# patchbay web UI + poller image (one image, two services: `patchbay` and
# `poller` in the stack file, compose.yaml). Optional env file at /data/.env,
# SQLite model at /data/patchbay.db.
#
# Dependencies come from uv.lock, never resolved at build time: a commit
# builds the same image next month as today, and a merged Dependabot PR is
# the only way a library version changes. --locked refuses a lockfile that
# has drifted from pyproject.toml, so a dependency edit that skipped
# `uv lock` fails the build instead of quietly floating.
FROM ghcr.io/astral-sh/uv:0.14.0 AS uv
FROM python:3.13-slim

# Plugins are wheels mounted at /plugins and installed offline at startup
# with uv; no git, compiler, or package index is needed or present.
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates \
 && rm -rf /var/lib/apt/lists/*

COPY --from=uv /uv /bin/uv
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

# Dependencies first, in their own layer, so an edit under src/ rebuilds in
# seconds instead of re-downloading fastapi, uvicorn, and pyvmomi every
# time. --no-install-project leaves patchbay itself out, so this layer
# depends on the lockfile alone.
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --extra web --no-install-project
COPY README.md LICENSE ./
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --extra web --no-editable
# Name what the image shipped with before anything is added at runtime, so
# uv excludes those packages from a plugin's dependencies and they stay at
# patchbay's versions.
RUN uv pip freeze --python /app/.venv/bin/python \
    | sed 's/[=@ ].*//' | sort -u > /app/patchbay-excludes.txt
ENV PATH="/app/.venv/bin:$PATH"
# Writable by any user, because the docs allow setting `user:`, and on
# site-packages' path through a .pth after patchbay's own libraries. The
# plugins folder itself is created by the first install, so the image does
# not ship a directory that overlayfs cannot replace.
RUN mkdir -m 777 /var/lib/patchbay \
 && /app/.venv/bin/python -c "import pathlib, sysconfig; pathlib.Path(sysconfig.get_paths()['purelib'], 'patchbay-plugins.pth').write_text('/var/lib/patchbay/plugins\n')"

# Runs as a fixed unprivileged user and never chowns anything. /data is
# owned by that user here, before VOLUME, so a fresh named volume inherits
# it. A bind mount keeps the host's ownership: docker-entrypoint.sh checks
# it and says how to fix a root-owned one from an earlier release.
# The stack file (#337) mounts named volumes at the other paths that patchbay
# writes: /share, and the requests, requests-config-backup, and engine-secrets volumes under
# /run/patchbay. Each exists here, owned by that user, so a new volume
# inherits the owner too, and the quick start needs no chown. The configs mount
# point is left out on purpose: the config backup engine writes it. The two link
# mount points are root's, group 10001, mode 0750, which is how the engines'
# setup leaves them: Podman gives a new volume the owner and mode of the folder
# in the first image that mounts it, and any of the four containers that mount
# a link volume can be that one (#438).
# /share is 755: what patchbay copies there is for a sync client, which often
# runs as another user.
RUN groupadd --gid 10001 patchbay \
 && useradd --uid 10001 --gid patchbay --no-create-home \
    --shell /usr/sbin/nologin patchbay \
 && mkdir -m 755 /run/patchbay /share \
 && mkdir -m 700 /data /run/patchbay/requests /run/patchbay/requests-config-backup /run/patchbay/engine \
 && chown patchbay:patchbay /data /share /run/patchbay/requests /run/patchbay/requests-config-backup /run/patchbay/engine \
 && mkdir -m 750 /run/patchbay/link /run/patchbay/link-config-backup \
 && chown 0:10001 /run/patchbay/link /run/patchbay/link-config-backup
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh

# bake the build identity in (shown in the UI header): pass
# --build-arg GIT_SHA=$(git rev-parse --short HEAD) at build time
ARG GIT_SHA=dev
ENV PATCHBAY_ENV=/data/.env \
    PATCHBAY_DB=/data/patchbay.db \
    PATCHBAY_BUILD=$GIT_SHA
VOLUME /data
EXPOSE 8080
USER 10001:10001

# Reads /healthz in the web container and passes in the poller's, which has
# no listener (src/patchbay/healthcheck.py). Reports, never restarts. A
# compose healthcheck: block overrides it.
HEALTHCHECK --interval=60s --timeout=10s --start-period=30s --retries=3 \
    CMD ["patchbay", "healthcheck"]

ENTRYPOINT ["docker-entrypoint.sh"]
# the web UI by default; the poller service overrides the command
CMD ["patchbay", "web", "--host", "0.0.0.0", "--port", "8080"]
