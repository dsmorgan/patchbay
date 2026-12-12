# patchbay-config-backup: the config backup engine (Oxidized today) at the
# version this release was tested with, plus one startup script. Nothing else
# in the upstream image changes: its files, licenses, and runit service layout
# stay as shipped.
#
# The tag AND the digest pin the engine. Dependabot proposes both together
# (.github/dependabot.yml); a merged bump ships in the next release.
FROM oxidized/oxidized:0.38.1@sha256:bc73a214316c18ab50a3021a34ab99eb72eb9845e13f0e7513f459546d411fc6

# the script keeps its executable bit from git
COPY entrypoint.sh /usr/local/bin/patchbay-entrypoint

# Upstream's ENTRYPOINT is `dumb-init --` and its CMD starts runit. Setting an
# ENTRYPOINT clears the inherited CMD, so the CMD is repeated here; keep it in
# step with upstream when Dependabot moves the version.
ENTRYPOINT ["/usr/local/bin/patchbay-entrypoint"]
CMD ["runsvdir", "-P", "/etc/service"]
