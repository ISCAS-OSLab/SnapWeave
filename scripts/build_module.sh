#!/usr/bin/env bash
set -euo pipefail
artifact_root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
make -C "$artifact_root/code/snapweave" "KDIR=${KDIR:-/lib/modules/$(uname -r)/build}"
echo "Load on the matching host: sudo bash scripts/load_snapweave_module.sh --module '$artifact_root/code/snapweave/snapweave.ko' --execute"
