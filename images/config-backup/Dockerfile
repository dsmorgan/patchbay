# patchbay-config-backup: the config backup engine (Oxidized today) at the
# version this release was tested with, plus a startup script and one more
# runit service. Nothing else in the upstream image changes: its files,
# licenses, and its own runit services stay as shipped.
#
# The tag AND the digest pin the engine. Dependabot proposes both together
# (.github/dependabot.yml); a merged bump ships in the next release.
FROM oxidized/oxidized:0.38.1@sha256:bc73a214316c18ab50a3021a34ab99eb72eb9845e13f0e7513f459546d411fc6

# the scripts keep their executable bits from git
# The link volume's mount point, as the entrypoint leaves it (root, group
# 10001, mode 0750): a new named volume copies the owner and mode of the
# folder in the first image that mounts it (#438).
RUN mkdir -p /run/patchbay \
 && mkdir -m 750 /run/patchbay/link-config-backup \
 && chown 0:10001 /run/patchbay/link-config-backup

COPY entrypoint.sh /usr/local/bin/patchbay-entrypoint
COPY devices.sh /usr/local/lib/patchbay/devices.sh
# Oxidized's hook for each device's run (#357): the config that patchbay
# writes names it, and patchbay reads what it records
COPY status.sh /usr/local/lib/patchbay/status.sh
# one more runit service beside upstream's (#356): picks up patchbay's changes
# to the device list and the config, and stops Oxidized while the list is
# empty instead of letting runit restart it in a loop
COPY watch.sh /etc/service/patchbay-watch/run

# Upstream's ENTRYPOINT is `dumb-init --` and its CMD starts runit. Setting an
# ENTRYPOINT clears the inherited CMD, so the CMD is repeated here; keep it in
# step with upstream when Dependabot moves the version.
ENTRYPOINT ["/usr/local/bin/patchbay-entrypoint"]
CMD ["runsvdir", "-P", "/etc/service"]
