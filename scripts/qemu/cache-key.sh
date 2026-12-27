#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/../.."
sha256sum scripts/qemu/{guest.config,build.sh} scripts/kernel_input.sh \
    tools/prepare_{lineage_rmap,native_readahead}_kernel.py \
    code/host-native-ra/lineage_ra_policy.h provenance/lineage-patch-lock.json \
    patches/lineage-patch.patch patches/host-kernel-native-readahead.{patch,json} |
    sha256sum | cut -c1-16
