#!/usr/bin/env bash
set -euo pipefail
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
module="$root/_work/snapweave-host/snapweave.ko"
usage() { echo 'Usage: sudo bash scripts/load_snapweave_module.sh [--module PATH] --execute'; }
execute=0
while (($#)); do
  case "$1" in
    --execute) execute=1 ;;
    --module) [[ $# -ge 2 ]] || { usage >&2; exit 2; }; module=$2; shift ;;
    --help|-h) usage; exit 0 ;;
    *) usage >&2; exit 2 ;;
  esac
  shift
done
if ((!execute)); then usage; exit 0; fi
[[ $EUID == 0 ]] || { echo 'Run with sudo.' >&2; exit 1; }
release=$(uname -r)
[[ "$release" == 7.0.14-lineage-patch && -r /sys/kernel/btf/vmlinux ]] || {
  echo 'Boot the lineage-patch kernel with BTF first.' >&2; exit 1;
}
module=$(realpath -e -- "$module")
[[ "$(modinfo -F name "$module")" == snapweave && "$(modinfo -F vermagic "$module")" == "$release "* ]] || {
  echo 'Expected snapweave.ko built for the running kernel.' >&2; exit 1;
}
expected=$(modinfo -F srcversion "$module")
[[ -n "$expected" ]] || { echo 'Module has no srcversion.' >&2; exit 1; }
sys=/sys/module/snapweave
options=(enable_file_rmap=1)
if [[ -d "$sys" ]]; then
  [[ "$(cat "$sys/refcnt")" == 0 ]] || { echo 'Active mappings; refusing to unload snapweave.' >&2; exit 1; }
  # Disable native readahead before restoring a mutually exclusive run policy.
  options+=(enable_native_run_readahead=N)
  for setting in disable_readahead enable_map_pages lookup_btree profile_forward_lookup enable_run_readahead enable_native_run_readahead; do
    options+=("$setting=$(cat "$sys/parameters/$setting")")
  done
  rmmod snapweave
fi
insmod "$module" "${options[@]}"
[[ -c /dev/snapweave && "$(cat "$sys/srcversion")" == "$expected" &&
   "$(cat "$sys/parameters/file_rmap_available")" == Y &&
   "$(cat "$sys/parameters/enable_file_rmap")" == Y ]] || {
  echo 'Loaded module failed device, srcversion or file-rmap checks.' >&2; exit 1;
}
echo "Loaded /dev/snapweave (srcversion=$expected)"
