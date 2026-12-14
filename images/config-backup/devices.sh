# patchbay-config-backup: what the entrypoint and the watcher both ask of the
# device list. Sourced, never run.
#
# patchbay may write the device list and the config itself (#356). It marks
# each file it owns with MARK on the first line, and it never writes over a
# file without it. Its list is tab-separated: name, address, model, user,
# password, enable password. A model that this Oxidized doesn't have makes
# Oxidized skip the device, and a list of skipped devices is as empty as no
# list: Oxidized exits at once, and runit would restart it in a loop. So for
# patchbay's list, a usable device line also names a model that Oxidized has.
#
# patchbay's config has Oxidized check each device's SSH host key (#425) and
# read its devices from the engine's copy of the list, hostkeys/router.db,
# which hostkeys.rb writes with only the devices whose key it has recorded.
# Then that copy is the list that must be usable.

dir=/home/oxidized/.config/oxidized
list=$dir/router.db
config=$dir/config
keyed=$dir/hostkeys/router.db
MARK='# patchbay: managed file, format 1'

# (`|| true`: the entrypoint runs with `set -e`)
[ -n "${model_dir:-}" ] ||
    model_dir=$(ruby -e 'print Gem::Specification.find_by_name("oxidized").gem_dir' 2>/dev/null || true)/lib/oxidized/model

# as_engine FUNCTION ARGS...: one of these functions, as the engine's user
# when this runs as root. patchbay's group can write in the engine's folder,
# so it could put a symlink there (#425): read as the engine's user, it
# reaches nothing that Oxidized itself couldn't read.
as_engine() {
    if [ "$(id -u)" = 0 ]; then
        chpst -u oxidized:oxidized env model_dir="$model_dir" \
            sh -c '. /usr/local/lib/patchbay/devices.sh && "$@"' devices "$@"
    else
        "$@"
    fi
}

# plain FILE: a regular file, not a symlink. patchbay's group can write in
# the engine's folder, so a name there could be a link to a FIFO or a device,
# where a read would block, or to a file that only root reads (#425): each
# file is checked before it is read.
plain() { [ -f "$1" ] && [ ! -L "$1" ]; }

# Oxidized reads its devices from router.db: the config is missing (a new
# install), or selects the csv source
gated() {
    if [ ! -e "$config" ] && [ ! -L "$config" ]; then return 0; fi
    plain "$config" && grep -q -E '^[[:space:]]*default:[[:space:]]*csv([[:space:]]|$)' "$config" 2>/dev/null
}

owned() {           # owned FILE: patchbay wrote it
    plain "$1" || return 1
    first=
    IFS= read -r first 2>/dev/null < "$1" || [ -n "$first" ] || return 1
    [ "$first" = "$MARK" ]
}

# reads: the list that Oxidized reads. The engine's copy when the config is
# patchbay's and names it, router.db otherwise
reads() {
    if owned "$config" && grep -q -F "file: \"$keyed\"" "$config" 2>/dev/null; then
        echo "$keyed"
    else
        echo "$list"
    fi
}

usable() { as_engine usable_here; }

# list_sum: a checksum of the list that Oxidized reads, read as the engine's
# user, or "none"
list_sum() { as_engine list_sum_here; }
list_sum_here() { src=$(reads); plain "$src" && { cksum < "$src"; } 2>/dev/null || echo none; }

usable_here() {
    src=$(reads)
    plain "$src" && [ -r "$src" ] || return 1
    if owned "$src"; then
        # a device line whose third field is a model of this Oxidized
        awk -F '\t' -v g="$model_dir" -v l="$dir/model" '
            /^[[:space:]]*#/ || !/[^[:space:]]/ { next }
            $3 ~ /^[a-z0-9_]+$/ && (system("test -f \"" g "/" $3 ".rb\"") == 0 ||
                                     system("test -f \"" l "/" $3 ".rb\"") == 0) { found = 1; exit }
            END { exit !found }' "$src" 2>/dev/null
    else
        # a device line has something other than whitespace before any '#'
        grep -q -E '^[[:space:]]*[^[:space:]#]' "$src" 2>/dev/null
    fi
}

why() {
    if [ "$(reads)" = "$keyed" ] && owned "$list"; then
        echo "has no device whose SSH host key the engine has recorded yet, with a model that Oxidized has: the engine asks each device for its key on port 22, and backs it up once it has one"
    elif [ ! -e "$list" ]; then echo "does not exist"
    elif [ -d "$list" ]; then echo "is a directory, not a file"
    elif [ ! -r "$list" ]; then echo "is not readable by uid $(id -u)"
    elif owned "$list"; then echo "has no device with a model that Oxidized has"
    else echo "has no device lines"
    fi
}
