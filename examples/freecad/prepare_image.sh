#!/usr/bin/env bash
# Build the Cube-compatible OCI image on the Docker host.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
work=$(realpath -m "${1:?usage: prepare_image.sh WORK_DIR [IMAGE_TAG]}")
image=${2:-snapweave-freecad:local}
mkdir -p "$work"
archive=osworld-v2-ubuntu-x86.before-20260716T053042Z-repo-update.qcow2.zip
hf download --repo-type dataset --revision v2026.06.24 xlangai/v2-image "$archive" --local-dir "$work"
echo "eb737ae70b49849e24af407de6a518439a23de05a8497096a948334ce0a909aa  $work/$archive" | sha256sum -c -
tmp=$(mktemp -d "$work/convert.XXXXXXXX")
trap 'rm -rf -- "$tmp"' EXIT
unzip -p "$work/$archive" osworld-v2-ubuntu-x86.qcow2 > "$tmp/source.qcow2"
guestfish --rw --format=qcow2 -a "$tmp/source.qcow2" <<EOF
run
e2fsck /dev/sda3 correct:true
mount-ro /dev/sda3 /
tar-out / "$tmp/rootfs.tar" numericowner:true excludes:./swapfile
EOF
docker import "$tmp/rootfs.tar" snapweave-osworld-rootfs:local
docker build -t "$image" -f "$here/Dockerfile" "$here"
