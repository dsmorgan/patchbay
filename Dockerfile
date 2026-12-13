# patchbay web UI + poller image (one image, two services — see
# docker-compose.example.yml). Config via env file mounted at /data/.env,
# SQLite model at /data/patchbay.db.
#
# Dependencies come from uv.lock, never resolved at build time: a commit
# builds the same image next month as today, and a merged Dependabot PR is
# the only way a library version changes. --locked refuses a lockfile that
# has drifted from pyproject.toml, so a dependency edit that skipped
# `uv lock` fails the build instead of quietly floating.
FROM ghcr.io/astral-sh/uv:0.13.15 AS uv
FROM python:3.13-slim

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
ENV PATH="/app/.venv/bin:$PATH"

# Runs as a fixed unprivileged user and never chowns anything. /data is
# owned by that user here, before VOLUME, so a fresh named volume inherits
# it. A bind mount keeps the host's ownership: docker-entrypoint.sh checks
# it and says how to fix a root-owned one from an earlier release.
# The stack file (#337) mounts named volumes at the other paths that patchbay
# writes: /share, and the requests and engine-secrets volumes under
# /run/patchbay. Each exists here, owned by that user, so a new volume
# inherits the owner too, and the quick start needs no chown. The link,
# link-config-backup, and configs mount points are left out on purpose: the engines write those.
# /share is 755: what patchbay copies there is for a sync client, which often
# runs as another user.
RUN groupadd --gid 10001 patchbay \
 && useradd --uid 10001 --gid patchbay --no-create-home \
    --shell /usr/sbin/nologin patchbay \
 && mkdir -m 755 /run/patchbay /share \
 && mkdir -m 700 /data /run/patchbay/requests /run/patchbay/engine \
 && chown patchbay:patchbay /data /share /run/patchbay/requests /run/patchbay/engine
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
