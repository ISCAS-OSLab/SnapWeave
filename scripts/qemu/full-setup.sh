#!/usr/bin/env bash
set -euo pipefail
disk=/dev/disk/by-id/virtio-sw-cube-data
[[ $(hostname) == snapweave-full && -b $disk && -c /dev/kvm ]] || exit 1
export DEBIAN_FRONTEND=noninteractive
apt-get -o Acquire::Retries=3 update
apt-get install -y docker.io docker-compose-v2 nvme-cli xfsprogs e2fsprogs curl jq git python3-venv build-essential rustc pkg-config libssl-dev zstd unzip zip nodejs npm
systemctl enable --now docker
usermod -aG docker ubuntu
if ! blkid "$disk"; then mkfs.xfs -m reflink=1 "$disk"; fi
[[ $(blkid -s TYPE -o value "$disk") == xfs ]]
mkdir -p /data/cubelet
grep -q '^/dev/disk/by-id/virtio-sw-cube-data ' /etc/fstab || echo "$disk /data/cubelet xfs defaults 0 0" >> /etc/fstab
mountpoint -q /data/cubelet || mount /data/cubelet
xfs_info /data/cubelet | grep reflink=1
