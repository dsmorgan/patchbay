# patchbay's image with this plugin in it, for Docker and Podman.
#
# PATCHBAY_VERSION picks the release. To build on another image, such as one
# you built yourself, set PATCHBAY_IMAGE instead.
ARG PATCHBAY_VERSION=latest
ARG PATCHBAY_IMAGE=ghcr.io/dsmorgan/patchbay:${PATCHBAY_VERSION}
FROM ${PATCHBAY_IMAGE}
USER root
COPY . /tmp/plugin
# keep every library that patchbay uses at the version it was tested with
RUN uv pip freeze --python /app/.venv/bin/python | grep -v '^patchbay' > /tmp/pins.txt
RUN uv pip install --python /app/.venv/bin/python --no-cache --constraints /tmp/pins.txt \
    /tmp/plugin && rm -rf /tmp/plugin /tmp/pins.txt
USER 10001:10001
