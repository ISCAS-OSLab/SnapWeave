#!/usr/bin/env bash
# Build a separate experimental kernel. Installation/reboot are always manual.
set -euo pipefail
artifact_root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
mode=${1:---objects}
[[ "$mode" == --objects || "$mode" == --image || "$mode" == --module || "$mode" == --incremental-image ]] || {
  echo 'Usage: bash scripts/build_lineage_patch.sh --objects|--image|--incremental-image|--module' >&2
  exit 2
}
source_dir=${LINEAGE_KERNEL_SOURCE_DIR:-"$artifact_root/_work/linux-lineage-patch"}
build_dir=${LINEAGE_KERNEL_BUILD_DIR:-"$artifact_root/cache/lineage-patch/build"}
module_dir="$artifact_root/_work/snapweave-host"
pristine=${LINEAGE_KERNEL_INPUT:-"$artifact_root/_work/kernel-input/linux-source-7.0.0"}
stages="$artifact_root/_work/kernel-preparation"
python3 "$artifact_root/tools/prepare_lineage_rmap_kernel.py" --source "$pristine" --destination "$stages/rmap"
python3 "$artifact_root/tools/prepare_native_readahead_kernel.py" --source "$stages/rmap" --destination "$stages/readahead"
python3 "$artifact_root/tools/prepare_multivma_readahead_kernel.py" --source "$stages/readahead" --destination "$stages/multivma"
python3 "$artifact_root/tools/prepare_host_kernel.py" --source "$stages/multivma" --destination "$source_dir" --refresh
mkdir -p "$build_dir"
extra=()
local_headers="$artifact_root/cache/lineage-patch/build-deps/usr/include"
if [[ -f "$local_headers/dwarf.h" ]]; then
  extra+=("HOSTCFLAGS=-O2 -I$local_headers" 'HOSTLDLIBS_gendwarfksyms=-l:libdw.so.1 -lelf -lz')
fi
kbuild() { make -C "$source_dir" O="$build_dir" "${extra[@]}" "$@"; }
# Use the public configuration for fresh builds.
baseline_config="$artifact_root/config/lineage-patch.config"
if [[ "$mode" == --incremental-image ]]; then
  test -s "$build_dir/vmlinux" && test -s "$build_dir/Module.symvers" || {
    echo 'Incremental image requires the existing lineage-patch build.' >&2; exit 1;
  }
  cmp "$baseline_config" "$build_dir/.config"
elif [[ ! -f "$build_dir/.config" ]]; then
  cp "$baseline_config" "$build_dir/.config"
  kbuild olddefconfig
fi
grep -qx 'CONFIG_LOCALVERSION="-lineage-patch"' "$build_dir/.config"
for symbol in LINEAGE_FILE_RMAP BPF_SYSCALL DEBUG_INFO_BTF DEBUG_INFO_BTF_MODULES; do
  grep -qx "CONFIG_${symbol}=y" "$build_dir/.config"
done
if [[ "$mode" == --objects ]]; then
  kbuild -j"${LINEAGE_KERNEL_JOBS:-8}" mm/lineage_batch_mmap.o mm/lineage_rmap.o
else
  if [[ "$mode" == --image || "$mode" == --incremental-image ]]; then
    command -v pahole >/dev/null
    available_kib=$(df -Pk "$build_dir" | awk 'NR == 2 {print $4}')
    [[ "$available_kib" -ge $((30 * 1024 * 1024)) ]] || {
      echo 'Require 30 GiB free for the separate BTF image/modules build; no old results are removed.' >&2
      exit 1
    }
    targets=(bzImage)
    if [[ "$mode" == --image ]]; then targets+=(modules); fi
    kbuild -j"${LINEAGE_KERNEL_JOBS:-8}" "${targets[@]}"
    if [[ "$mode" == --incremental-image ]]; then
      # bzImage refreshes built-in exports in vmlinux.symvers only. Retain
      # the existing in-tree module exports when building the external module.
      test -s "$build_dir/vmlinux.symvers"
      symbols=$(mktemp "$build_dir/.Module.symvers.XXXXXXXX")
      trap 'rm -f -- "$symbols"' EXIT
      { cat "$build_dir/vmlinux.symvers"
        awk '$3 != "vmlinux"' "$build_dir/Module.symvers"
      } > "$symbols"
      chmod --reference="$build_dir/Module.symvers" "$symbols"
      mv -- "$symbols" "$build_dir/Module.symvers"
      trap - EXIT
    fi
    readelf --wide --section-headers "$build_dir/vmlinux" | awk '$0 ~ / \.BTF / {found=1} END {exit !found}'
  fi
  test -s "$build_dir/Module.symvers"
  mkdir -p "$module_dir"
  cp "$artifact_root/code/snapweave/snapweave.c" \
     "$artifact_root/code/snapweave/snapweave_uapi.h" \
     "$artifact_root/code/snapweave/lineage_ra_window.h" \
     "$artifact_root/code/snapweave/lineage_lookup.h" \
     "$artifact_root/code/snapweave/Makefile" "$module_dir/"
  kbuild M="$module_dir" MO="$module_dir" -j"${LINEAGE_KERNEL_JOBS:-8}" modules
  test -s "$module_dir/snapweave.ko"
fi
echo "PASS: lineage-patch $mode built in $build_dir"
echo 'No kernel installed, GRUB edited, module loaded or reboot performed.'
