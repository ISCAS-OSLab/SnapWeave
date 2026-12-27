#!/usr/bin/env bash
set -euo pipefail
artifact_root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
cube_source="${CUBE_SOURCE_DIR:-$artifact_root/_work/CubeSandbox}"
[[ -f "$cube_source/ARTIFACT-PROVENANCE.json" ]] || { echo 'Run scripts/prepare_cube.py first.' >&2; exit 1; }
expected_commit=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["base_commit"])' "$artifact_root/provenance/source-lock.json")
[[ "$(git -C "$cube_source" rev-parse HEAD)" == "$expected_commit" ]] || { echo "Refusing unexpected Cube baseline; expected $expected_commit (the DB-compatible v0.7.x baseline)." >&2; exit 1; }
python3 "$artifact_root/scripts/check_artifact.py" --prepared-cube "$cube_source"
guest_kernel="${ONE_CLICK_CUBE_KERNEL_VMLINUX:-$cube_source/deploy/one-click/assets/kernel-artifacts/vmlinux}"
[[ -f "$guest_kernel" ]] || { echo "Prepare the Guest kernel: $guest_kernel (see INSTALL.md)." >&2; exit 1; }
if [[ "${1:-}" != --execute ]]; then
  echo "Will build a full release bundle from: $cube_source"
  echo 'Docker access and substantial build time/disk are required. No deployment is performed.'
  echo 'Run with --execute after reviewing upstream deploy/one-click scripts.'
  exit 0
fi
cd "$cube_source"
exec bash deploy/one-click/build-release-bundle-builder.sh
