#!/usr/bin/env bash
# Fetch and verify the same Ubuntu source package for both build paths.
set -euo pipefail
cd "$(dirname "$0")/.."
dir=$(realpath -m "${1:?usage: bash scripts/kernel_input.sh OUTPUT_DIRECTORY}")
read -r filename digest < <(python3 - <<'PY'
import json
lock = json.load(open("provenance/lineage-patch-lock.json"))
name, version = lock["source_package"].split("=")
print(f"{name}_{version}_all.deb", lock["deb_sha256"])
PY
)
mkdir -p "$dir"
pkg=${SNAPWEAVE_KERNEL_DEB:-"$dir/$filename"}
if [[ ! -f "$pkg" ]]; then
    [[ -z ${SNAPWEAVE_KERNEL_DEB:-} ]] || { echo "Missing $pkg" >&2; exit 1; }
    curl -fL --retry 3 "https://archive.ubuntu.com/ubuntu/pool/main/l/linux/$filename" -o "$pkg.part"
    printf '%s  %s\n' "$digest" "$pkg.part" | sha256sum -c -
    mv "$pkg.part" "$pkg"
fi
printf '%s  %s\n' "$digest" "$pkg" | sha256sum -c -
if [[ ! -d "$dir/linux-source-7.0.0" ]]; then
    tmp=$(mktemp -d "$dir/unpack.XXXXXXXX")
    trap 'rm -rf -- "$tmp"' EXIT
    dpkg-deb -x "$pkg" "$tmp/deb"
    tar -xf "$tmp/deb/usr/src/linux-source-7.0.0.tar.bz2" -C "$tmp"
    mv -T "$tmp/linux-source-7.0.0" "$dir/linux-source-7.0.0"
fi
