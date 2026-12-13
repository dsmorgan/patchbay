# patchbay-config-backup: what the entrypoint and the watcher both ask of the
# device list. Sourced, never run.
#
# patchbay may write the device list and the config itself (#356). It marks
# each file it owns with MARK on the first line, and it never writes over a
# file without it. Its list is tab-separated: name, address, model, user,
# password. A model that this Oxidized doesn't have makes Oxidized skip the
# device, and a list of skipped devices is as empty as no list: Oxidized exits
# at once, and runit would restart it in a loop. So for patchbay's list, a
# usable device line also names a model that Oxidized has.

dir=/home/oxidized/.config/oxidized
list=$dir/router.db
config=$dir/config
MARK='# patchbay: managed file, format 1'

# (`|| true`: the entrypoint runs with `set -e`)
model_dir=$(ruby -e 'print Gem::Specification.find_by_name("oxidized").gem_dir' 2>/dev/null || true)/lib/oxidized/model

# Oxidized reads its devices from router.db: the config is missing (a new
# install), or selects the csv source
gated() {
    [ ! -e "$config" ] || grep -q -E '^[[:space:]]*default:[[:space:]]*csv([[:space:]]|$)' "$config" 2>/dev/null
}

owned() {           # owned FILE: patchbay wrote it
    first=
    IFS= read -r first 2>/dev/null < "$1" || [ -n "$first" ] || return 1
    [ "$first" = "$MARK" ]
}

usable() {
    [ -f "$list" ] && [ -r "$list" ] || return 1
    if owned "$list"; then
        # a device line whose third field is a model of this Oxidized
        awk -F '\t' -v g="$model_dir" -v l="$dir/model" '
            /^[[:space:]]*#/ || !/[^[:space:]]/ { next }
            $3 ~ /^[a-z0-9_]+$/ && (system("test -f \"" g "/" $3 ".rb\"") == 0 ||
                                     system("test -f \"" l "/" $3 ".rb\"") == 0) { found = 1; exit }
            END { exit !found }' "$list" 2>/dev/null
    else
        # a device line has something other than whitespace before any '#'
        grep -q -E '^[[:space:]]*[^[:space:]#]' "$list" 2>/dev/null
    fi
}

why() {
    if [ ! -e "$list" ]; then echo "does not exist"
    elif [ -d "$list" ]; then echo "is a directory, not a file"
    elif [ ! -r "$list" ]; then echo "is not readable by uid $(id -u)"
    elif owned "$list"; then echo "has no device with a model that Oxidized has"
    else echo "has no device lines"
    fi
}
