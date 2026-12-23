# patchbay-monitor: the monitoring engine (LibreNMS today) at the version this
# release was tested with, plus a startup script and the setup it starts
# (#350), the rotation of its credentials from Ops (#353), and the change of
# an SNMP credential's secret for its devices (#415). Nothing else in the upstream image changes: its user, files,
# licenses, health check, and service layout stay as shipped.
#
# The tag AND the digest pin the engine. Dependabot proposes both together
# (.github/dependabot.yml); a merged bump ships in the next release.
FROM librenms/librenms:26.12.0@sha256:4f6dda4c4b31b0edd574ea3ca094000f663bb6e1009c618809cab9466d772946

# The mount points of the volumes that this image shares with patchbay's, with
# the same owners and modes as in patchbay's image: the link volume's as the
# setup leaves it (root, group 10001, mode 0750), and the requests and
# engine-secrets volumes' as patchbay's (uid and gid 10001, mode 0700). A new
# named volume copies the owner and mode of the folder in the image that
# mounts it, whichever container starts first (#438). Podman 5 does so again
# at each start while the volume is empty, and gives it to root when the image
# has no such folder, so a missing one here took the requests volume away from
# patchbay (#671). tests/test_stack.py compares every shared volume.
RUN mkdir -p /run/patchbay \
 && mkdir -m 750 /run/patchbay/link \
 && chown 0:10001 /run/patchbay/link \
 && mkdir -m 700 /run/patchbay/requests /run/patchbay/engine \
 && chown 10001:10001 /run/patchbay/requests /run/patchbay/engine

# the scripts keep their executable bits from git
COPY entrypoint.sh /usr/local/bin/patchbay-entrypoint
COPY setup.sh /usr/local/bin/patchbay-setup
# the database password's rotation from Ops (#353), and the change of an SNMP
# credential that devices use (#415), which setup.sh runs
COPY rotate-db.php /usr/local/lib/patchbay/rotate-db.php
COPY rotate-snmp.php /usr/local/lib/patchbay/rotate-snmp.php

# Upstream's ENTRYPOINT is /init (s6-overlay) with no CMD. The script passes
# every argument and the whole environment through to it, so the web service
# and the dispatcher role (SIDECAR_DISPATCHER=1) behave exactly as upstream.
ENTRYPOINT ["/usr/local/bin/patchbay-entrypoint"]
