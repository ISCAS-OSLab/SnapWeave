#!/usr/bin/env bash
# Build an isolated guest kernel. The host kernel and bootloader are untouched.
set -euo pipefail
cd "$(dirname "$0")/../.."
cache=${1:?missing cache directory}
jobs=${SNAPWEAVE_JOBS:-8}
[[ $jobs =~ ^[1-9][0-9]*$ ]] || { echo 'Invalid SNAPWEAVE_JOBS' >&2; exit 2; }
if [[ ! -f "$cache/linux/LINEAGE-NATIVE-RA-PROVENANCE.json" ]]; then
    bash scripts/kernel_input.sh "$cache/input"
    python3 tools/prepare_lineage_rmap_kernel.py --source "$cache/input/linux-source-7.0.0" --destination "$cache/rmap"
    python3 tools/prepare_native_readahead_kernel.py --source "$cache/rmap" --destination "$cache/linux"
fi
build="$cache/build"
kernel() { make -s -C "$cache/linux" O="$build" "$@"; }
kernel KCONFIG_ALLCONFIG="$PWD/scripts/qemu/guest.config" allnoconfig
if grep -Fxvf "$build/.config" scripts/qemu/guest.config; then
    echo 'Guest kernel configuration above was not selected' >&2
    exit 1
fi
kernel -j"$jobs" bzImage modules
test -s "$build/arch/x86/boot/bzImage"
test -s "$build/Module.symvers"
