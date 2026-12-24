#!/bin/sh
# patchbay-config-backup: Oxidized's exec hook for node_success and
# node_fail (#357), which the config that patchbay writes names. It records
# each device's last run in the engine's folder, where patchbay reads it:
# the config that patchbay writes turns Oxidized's web listener off, and the
# web API was the only place that said how each device's last run went.
#
# One file for each device, status/<name>, one line of fields separated by
# tabs: the format (1), the name, the run's status (success, no_connection,
# ...), when it ended (epoch seconds, UTC), the model's name in Oxidized,
# and since #425 the error's class (such as Net::SSH::HostKeyMismatch, when
# the device presented another SSH host key than the recorded one) and the
# SHA-256 fingerprint that the error names, each empty without one, and
# empty for node_success: Oxidized keeps a node's last error after a run
# that succeeds. Since #682, one more: `login` when the error's text says that
# the device closed the connection after too many refused logins, which
# Oxidized reports with the class of any closed connection. The word alone,
# never the text, which can quote what the device sent. A reader takes the fields it knows: the format only adds
# fields.
# Written whole to a temporary file, then renamed, as Oxidized's user: the
# folder's group, which patchbay is in, can read it.
#
# Oxidized runs it with only the OX_* variables, so PATH is set here. It
# reads no login, writes nothing else, and sends nothing over the network.
# It always exits 0: a hook that fails would only add an error to the log.
PATH=/usr/sbin:/usr/bin:/sbin:/bin
umask 027           # the folder's group reads, whatever Oxidized's umask is
dir=/home/oxidized/.config/oxidized/status

name=${OX_NODE_NAME:-}
case $name in
    ''|.*|*[!A-Za-z0-9._:-]*) exit 0 ;;   # patchbay's names: a hostname or an address
esac
case ${OX_EVENT:-} in
    node_success|node_fail) ;;
    *) exit 0 ;;
esac
status=${OX_JOB_STATUS:-}
case $status in
    ''|*[!a-z_]*) status=fail ;;
esac
model=${OX_NODE_MODEL:-}
case $model in
    *[!A-Za-z0-9_:]*) model= ;;
esac

# a failed run's error: Oxidized never clears a node's error, so a run that
# succeeds still has the last failure's
error= presented= hint=
if [ "$OX_EVENT" = node_fail ]; then
    error=${OX_ERR_TYPE:-}
    case $error in
        *[!A-Za-z0-9_:]*) error= ;;
    esac
    [ ${#error} -le 128 ] || error=
    # only a fingerprint from the error's text, never the rest of it
    presented=$(printf '%s' "${OX_ERR_REASON:-}" | grep -o 'SHA256:[A-Za-z0-9+/]\{43\}' | head -n 1)
    # OpenSSH's words, and those of most switches
    if printf '%s' "${OX_ERR_REASON:-}" | grep -q -i 'too many authentication failures'; then
        hint=login
    fi
fi

mkdir -p "$dir" 2> /dev/null
tmp="$dir/.$name.$$"
if printf '1\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$name" "$status" "$(date -u +%s)" "$model" \
        "$error" "$presented" "$hint" > "$tmp" 2> /dev/null; then
    mv -f "$tmp" "$dir/$name" 2> /dev/null || rm -f "$tmp"
else
    rm -f "$tmp"
fi
exit 0
