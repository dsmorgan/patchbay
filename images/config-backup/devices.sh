# patchbay-config-backup: what the entrypoint and the watcher both ask of the
# device list. Sourced, never run.
#
# patchbay may write the device list and the config itself (#356). It marks
# each file it owns with MARK on the first line, and it never writes over a
# file without it. Its list is tab-separated: name, address, model, user,
# password, enable password. A model that this Oxidized doesn't have makes
# Oxidized skip the device, and a list of skipped devices is as empty as no
# list: Oxidized exits at once, and runit would restart it in a loop. So for
# patchbay's list, a usable device line also names a model that Oxidized has:
# one on the image's list of them (models.rb), or one that hostkeys.rb found
# Oxidized's loader takes from the engine's own folder, model/<name>.rb, and
# named in hostkeys/state.json.
#
# patchbay's config has Oxidized check each device's SSH host key (#425) and
# read its devices from the engine's copy of the list, hostkeys/router.db,
# which hostkeys.rb writes with only the devices whose key it has recorded.
# Then that copy is the list that must be usable. A config of patchbay's that
# doesn't name the copy is from an earlier release: it has Oxidized read
# patchbay's list itself, with no host key check, and with devices whose
# model Oxidized may not have, and Oxidized logs the password of each of
# those. Until patchbay writes its config again, at its next poll, no list
# is usable.

dir=/home/oxidized/.config/oxidized
list=$dir/router.db
config=$dir/config
keyed=$dir/hostkeys/router.db
state=$dir/hostkeys/state.json
MARK='# patchbay: managed file, format 1'
models=/usr/local/lib/patchbay/models   # the models that this Oxidized has (models.rb)
lib=/usr/local/lib/patchbay/devices.sh  # this file, as the image installs it
# the seconds that one check may take (as_engine)
limit=10

# Every read of the engine's folder happens as the engine's user, never as
# root: patchbay's group can write in that folder (#425), so a name there
# could be a link to a file that only root reads. Each public function below
# runs its _here twin through as_engine, under a time limit, so a link to a
# FIFO, which `plain` refuses before the read but which could be swapped in
# after it, blocks nothing for more than a few seconds.
#
# The limit runs as the engine's user too: chpst switches users first, then
# runs `timeout`. The container has no KILL capability, so a `timeout` that
# ran as root couldn't signal the engine user's shell, and a read blocked on
# a FIFO would block it forever. `-k 2` kills what TERM didn't stop.

# as_engine FUNCTION ARGS...: one of these functions, as the engine's user
# when this runs as root, within `limit` seconds (it fails after that)
as_engine() {
    if [ "$(id -u)" = 0 ]; then
        chpst -u oxidized:oxidized timeout -k 2 "$limit" sh -c '. "$0" && "$@"' "$lib" "$@"
    else
        "$@"
    fi
}

# plain FILE: a regular file, not a symlink: a link to a FIFO or a device,
# where a read would block, is refused before the read
plain() { [ -f "$1" ] && [ ! -L "$1" ]; }

# gated: Oxidized reads its devices from router.db: the config is missing
# (a new install), or selects the csv source
gated() { as_engine gated_here; }
gated_here() {
    if [ ! -e "$config" ] && [ ! -L "$config" ]; then return 0; fi
    plain "$config" && grep -q -E '^[[:space:]]*default:[[:space:]]*csv([[:space:]]|$)' "$config" 2>/dev/null
}

# owned FILE: patchbay wrote it
owned() { as_engine owned_here "$1"; }
owned_here() {
    plain "$1" || return 1
    first=
    IFS= read -r first 2>/dev/null < "$1" || [ -n "$first" ] || return 1
    [ "$first" = "$MARK" ]
}

# names_keyed_here: the config names the engine's copy of the list
names_keyed_here() { grep -q -F "file: \"$keyed\"" "$config" 2>/dev/null; }

# early_here: the config is patchbay's from a release before #425, which
# doesn't name the engine's copy
early_here() { owned_here "$config" && ! names_keyed_here; }

# reads: the list that Oxidized reads. The engine's copy when the config is
# patchbay's and names it, router.db otherwise
reads() { as_engine reads_here; }
reads_here() {
    if owned_here "$config" && names_keyed_here; then
        echo "$keyed"
    else
        echo "$list"
    fi
}

# file_sum FILE: its checksum, or "none"
file_sum() { as_engine file_sum_here "$1"; }
file_sum_here() { plain "$1" && { cksum < "$1"; } 2>/dev/null || echo none; }

# list_sum: the checksum of the list that Oxidized reads, or "none"
list_sum() { as_engine list_sum_here; }
list_sum_here() { file_sum_here "$(reads_here)"; }

usable() { as_engine usable_here; }
usable_here() {
    early_here && return 1
    src=$(reads_here)
    plain "$src" && [ -r "$src" ] || return 1
    if owned_here "$src"; then
        # a device line whose third field is a model of this Oxidized: on the
        # image's list, or on the list of models in state.json, which
        # hostkeys.rb writes as the engine's user (pretty-printed JSON: the
        # top-level "models" array, one name to a line)
        s=
        plain "$state" && s=$state
        awk -F '\t' -v m="$models" -v s="$s" '
            BEGIN {
                while ((getline n < m) > 0) known[n] = 1
                while (s != "" && (getline line < s) > 0) {
                    if (line ~ /^  "models": \[$/) { on = 1; continue }
                    if (on && line ~ /^  \]/) break
                    if (on && line ~ /^    "[a-z0-9_]+",?$/) { gsub(/[ ",]/, "", line); known[line] = 1 }
                }
            }
            /^[[:space:]]*#/ || !/[^[:space:]]/ { next }
            $3 ~ /^[a-z0-9_]+$/ && length($3) <= 40 && ($3 in known) { found = 1; exit }
            END { exit !found }' "$src" 2>/dev/null
    else
        # a device line has something other than whitespace before any '#'
        grep -q -E '^[[:space:]]*[^[:space:]#]' "$src" 2>/dev/null
    fi
}

# held_here: hostkeys.rb keeps a device whose line changed out of the engine's
# copy for now (#682), as state.json says (pretty-printed: one key to a line)
held_here() { plain "$state" && grep -q -E '^ +"held": true,?$' "$state" 2>/dev/null; }

why() { as_engine why_here; }
why_here() {
    if early_here; then
        echo "is patchbay's, and the config beside it is from an earlier patchbay, which doesn't have Oxidized check SSH host keys: the engine waits until patchbay writes its config again, at its next poll"
    elif [ "$(reads_here)" = "$keyed" ] && owned_here "$list" && held_here; then
        echo "has no device for Oxidized right now: the login, model, or address of a device changed, so the engine keeps it out of Oxidized's list for about 20 seconds, then has Oxidized try it again"
    elif [ "$(reads_here)" = "$keyed" ] && owned_here "$list"; then
        echo "has no device whose SSH host key the engine has recorded yet, with a model that Oxidized has: the engine asks each device for its key on port 22, and backs it up once it has one"
    elif [ ! -e "$list" ]; then echo "does not exist"
    elif [ -d "$list" ]; then echo "is a directory, not a file"
    elif [ ! -r "$list" ]; then echo "is not readable by the engine's user"
    elif owned_here "$list"; then echo "has no device with a model that Oxidized has"
    else echo "has no device lines"
    fi
}
