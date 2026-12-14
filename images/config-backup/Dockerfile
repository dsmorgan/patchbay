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
# The mount point of its own requests volume, requests-config-backup, as
# patchbay's image makes it (uid and gid 10001, mode 0700), for the same
# reason: the engine only reads it (#425).
RUN mkdir -p /run/patchbay \
 && mkdir -m 750 /run/patchbay/link-config-backup \
 && chown 0:10001 /run/patchbay/link-config-backup \
 && mkdir -m 700 /run/patchbay/requests-config-backup \
 && chown 10001:10001 /run/patchbay/requests-config-backup

COPY entrypoint.sh /usr/local/bin/patchbay-entrypoint
COPY devices.sh /usr/local/lib/patchbay/devices.sh
# the models that this Oxidized has, listed with its own code (#425): only a
# device with one of them reaches Oxidized's list, since Oxidized logs the
# whole node, logins included, for a model that it hasn't got. The checks
# fail the build if the list looks wrong, say after a version bump. The
# aliases of Oxidized's default model_map go beside it, with their models
COPY models.rb /usr/local/lib/patchbay/models.rb
RUN ruby /usr/local/lib/patchbay/models.rb > /usr/local/lib/patchbay/models \
 && ruby /usr/local/lib/patchbay/models.rb --aliases > /usr/local/lib/patchbay/model_aliases \
 && ruby /usr/local/lib/patchbay/models.rb --classes > /usr/local/lib/patchbay/model_classes \
 && [ "$(grep -c . /usr/local/lib/patchbay/models)" -ge 100 ] \
 && grep -qx ios /usr/local/lib/patchbay/models \
 && grep -qx cisco /usr/local/lib/patchbay/models \
 && ! grep -qxE 'model|outputs|macros' /usr/local/lib/patchbay/models \
 && grep -qx 'cisco ios' /usr/local/lib/patchbay/model_aliases \
 && grep -qx 'iosxe ios' /usr/local/lib/patchbay/model_classes
# Oxidized's hook for each device's run (#357): the config that patchbay
# writes names it, and patchbay reads what it records
COPY status.sh /usr/local/lib/patchbay/status.sh
# one more runit service beside upstream's (#356): picks up patchbay's changes
# to the device list and the config, and stops Oxidized while the list is
# empty instead of letting runit restart it in a loop
COPY watch.sh /etc/service/patchbay-watch/run
# one more (#425): records each device's SSH host key, which the config that
# patchbay writes has Oxidized check, and forgets one when patchbay asks
COPY hostkeys.rb /etc/service/patchbay-hostkeys/run
# the SSH algorithms that patchbay's settings take (#448), which it lists
# like patchbay: each must be one that this Oxidized's net-ssh has, or the
# build fails, say after a version bump
RUN ruby -e 'load "/etc/service/patchbay-hostkeys/run"; require "net/ssh"; \
      have = Net::SSH::Transport::Algorithms::ALGORITHMS; \
      off = PatchbayHostKeys::SSH_ALGORITHMS.flat_map { |var, names| names - have[PatchbayHostKeys::SSH_OPTIONS[var]] }; \
      abort("net-ssh lacks: #{off.join(", ")}") unless off.empty?'
# where Oxidized's SSH library finds those keys: in the engine's own volume
COPY ssh_config /etc/ssh/ssh_config.d/patchbay.conf

# Upstream's ENTRYPOINT is `dumb-init --` and its CMD starts runit. Setting an
# ENTRYPOINT clears the inherited CMD, so the CMD is repeated here; keep it in
# step with upstream when Dependabot moves the version.
ENTRYPOINT ["/usr/local/bin/patchbay-entrypoint"]
CMD ["runsvdir", "-P", "/etc/service"]
