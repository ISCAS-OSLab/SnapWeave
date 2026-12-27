#!/usr/bin/env bash
# Replace only an idle module, retain the current file-rmap mode, test, then
# leave the new module at normal readahead for paired experiments.
set -euo pipefail
module_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
if [[ "$EUID" != 0 ]]; then
  echo "Run with sudo bash $0" >&2
  exit 1
fi
if [[ "$(getconf PAGESIZE)" != 4096 ]]; then
  echo "This test requires 4 KiB pages" >&2
  exit 1
fi
if [[ "$(modinfo -F vermagic "$module_dir/snapweave.ko")" != "$(uname -r) "* ]]; then
  echo "Module was not built for the running kernel; run make first" >&2
  exit 1
fi
modinfo -p "$module_dir/snapweave.ko" | awk -F: '$1 == "enable_run_readahead" {found=1} END {exit !found}'
test -f "$module_dir/test_run_readahead.py"
test -d /data/cubelet/storage/xfs
python3 --version
file_rmap=N
if [[ -d /sys/module/snapweave ]]; then
  if [[ "$(</sys/module/snapweave/refcnt)" != 0 ]]; then
    echo "Stop existing SnapWeave sandboxes first; refcnt must be 0" >&2
    exit 1
  fi
  if [[ -r /sys/module/snapweave/parameters/enable_file_rmap ]]; then
    file_rmap="$(</sys/module/snapweave/parameters/enable_file_rmap)"
  fi
  rmmod snapweave
fi
insmod "$module_dir/snapweave.ko" disable_readahead=0 enable_map_pages=1 \
  enable_file_rmap="$file_rmap" enable_run_readahead=1
restore_normal() {
  if [[ "$(</sys/module/snapweave/refcnt)" = 0 ]]; then
    printf 'N\n' > /sys/module/snapweave/parameters/enable_run_readahead
  else
    echo "WARNING: live mappings remain; not changing readahead policy" >&2
  fi
}
trap restore_normal EXIT
echo "Loaded module; retained enable_file_rmap=$file_rmap"
python3 "$module_dir/test_run_readahead.py" --source-dir /data/cubelet/storage/xfs
test "$(</sys/module/snapweave/refcnt)" = 0
printf 'N\n' > /sys/module/snapweave/parameters/enable_run_readahead
echo "PASS: new module ready; normal readahead restored, refcnt=0"
