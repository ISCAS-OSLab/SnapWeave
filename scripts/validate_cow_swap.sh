#!/bin/sh
# Validate one CoW page using the current host configuration.
set -eu
usage() { echo 'Usage: sudo sh scripts/validate_cow_swap.sh --execute [--temporary-swap]'; }
execute=0
temporary_swap=0
for option in "$@"; do
    case "$option" in
        --execute) execute=1 ;;
        --temporary-swap) temporary_swap=1 ;;
        --help|-h) usage; exit 0 ;;
        *) usage >&2; exit 2 ;;
    esac
done
[ "$execute" = 1 ] || { usage; exit 0; }
skip() { echo "SKIP: $*"; exit 77; }
if [ "$temporary_swap" = 0 ]; then
    awk '/^SwapFree:/ { found=($2 >= 4) } END { exit !found }' /proc/meminfo || skip 'no free host swap; use --temporary-swap'
fi
[ "$(id -u)" = 0 ] || skip 'root required for device access and pagemap PFNs'
[ -c /dev/snapweave ] || skip 'SnapWeave device unavailable'
params=/sys/module/snapweave/parameters
[ "$(cat "$params/enable_file_rmap")" = Y ] || skip 'file rmap disabled'
[ "$(getconf PAGESIZE)" = 4096 ] || skip '4 KiB pages required'
# Check the caller's visible cgroup v2 hierarchy, including parent limits.
relative=$(sed -n 's/^0:://p' /proc/self/cgroup)
if [ -n "$relative" ]; then
    group=/sys/fs/cgroup${relative%/}
    while [ "$group" != /sys/fs ]; do
        limit=$group/memory.swap.max
        if [ -r "$limit" ] && [ "$(cat "$limit")" = 0 ]; then
            skip "swap disabled by $limit"
        fi
        group=$(dirname "$group")
    done
fi
root=$(cd "$(dirname "$0")/.." && pwd)
tmp=${TMPDIR:-/var/tmp}
case $(stat -f -c %T "$tmp") in tmpfs|ramfs) skip 'select disk-backed TMPDIR';; esac
work=$(mktemp -d "$tmp/lineage-cow-swap.XXXXXXXX")
swapdir=
cleanup() {
    rc=$?
    trap - EXIT
    trap '' HUP INT TERM
    if [ -n "$swapdir" ]; then
        swapfile="$swapdir/swapfile"
        if awk -v f="$swapfile" '$1 == f { active=1 } END { exit !active }' /proc/swaps; then
            if ! swapoff "$swapfile"; then
                echo "Cleanup failed; swap file retained. Run: sudo swapoff $swapfile" >&2
                exit 1
            fi
            echo "Temporary swap disabled: $swapfile"
        fi
        rm -f -- "$swapfile"
        rmdir -- "$swapdir"
    fi
    rm -f -- "$work/probe" "$work/default" "$work/source"
    rmdir -- "$work"
    exit "$rc"
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
cc -O2 -Wall -Wextra -Werror -I"$root/code/snapweave" "$root/tests/fixtures/lineage_cow_swap.c" -o "$work/probe"
if [ "$temporary_swap" = 1 ]; then
    umask 077
    swapdir=$(mktemp -d /var/tmp/lineage-test-swap.XXXXXXXX)
    swapfile="$swapdir/swapfile"
    dd if=/dev/zero of="$swapfile" bs=1M count=64 2>/dev/null
    chmod 600 "$swapfile"
    mkswap "$swapfile" >/dev/null
    swapon "$swapfile"
    echo "Temporary host swap enabled (64 MiB): $swapfile"
fi
(cd "$work" && ./probe "$(cat "$params/lookup_btree")")
