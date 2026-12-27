#!/usr/bin/env bash
set -euo pipefail
if [[ "${1:-}" != --execute ]]; then
  echo 'Dedicated Ubuntu host only. Installs build/measurement prerequisites.'
  echo 'Review this file, then run: bash scripts/install_host_deps.sh --execute'
  exit 0
fi
source /etc/os-release
[[ "$ID" == ubuntu || "$ID" == debian ]] || { echo 'Use the documented equivalent packages on other distributions.' >&2; exit 1; }
docker_packages=()
if ! command -v docker >/dev/null; then
  docker_packages+=(docker.io)
fi
sudo apt-get update
sudo apt-get install -y git curl ca-certificates build-essential pkg-config rustc \
  linux-libc-dev xfsprogs e2fsprogs jq numactl sysstat \
  python3 python3-venv python3-pip libssl-dev musl-tools protobuf-compiler \
  libelf-dev zlib1g-dev libclang-dev clang llvm kmod zstd \
  libx11-6 libx11-dev "${docker_packages[@]}"
echo 'No disk was formatted, no Cube service installed, no kernel module loaded.'
echo 'Start Docker explicitly when ready: sudo systemctl enable --now docker'
