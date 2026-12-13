# patchbay-monitor: the monitoring engine (LibreNMS today) at the version this
# release was tested with, plus a startup script and the setup it starts
# (#350), and the rotation of its credentials from Ops (#353). Nothing else in the upstream image changes: its user, files,
# licenses, health check, and service layout stay as shipped.
#
# The tag AND the digest pin the engine. Dependabot proposes both together
# (.github/dependabot.yml); a merged bump ships in the next release.
FROM librenms/librenms:26.11.0@sha256:5c630444fb305d3f45a7855d33c5eb73a61449aed4b6bc6c2dcd99651f727515

# the scripts keep their executable bits from git
COPY entrypoint.sh /usr/local/bin/patchbay-entrypoint
COPY setup.sh /usr/local/bin/patchbay-setup
# the database password's rotation from Ops (#353), which setup.sh runs
COPY rotate-db.php /usr/local/lib/patchbay/rotate-db.php

# Upstream's ENTRYPOINT is /init (s6-overlay) with no CMD. The script passes
# every argument and the whole environment through to it, so the web service
# and the dispatcher role (SIDECAR_DISPATCHER=1) behave exactly as upstream.
ENTRYPOINT ["/usr/local/bin/patchbay-entrypoint"]
